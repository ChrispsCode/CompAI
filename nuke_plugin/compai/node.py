"""
node.py - builds the Nuke node for an installed workflow.

Every node is a Group with the same standard parts: prompt and seed, a size
section, output dir and versioning, Generate / Cancel, a Results tab, and an
internal Read -> Reformat -> Output so the result flows downstream like a
plate. Workflows that take images also get inputs that are written out as
sRGB PNGs for Comfy.

The size comes from the first input or the format, either at its own size
or at its aspect scaled to a megapixel budget, always snapped to the model's
grid. The first input is fitted to that size (crop, pad or stretch, the
'input fit' knob); other inputs go at their own aspect. With 'resize result
back' on, the result is resized to the first input or the format, undoing
the fit, so it lines up with what went in. An image already at the size it
is sent at passes through untouched.

Between the prompt and seed and the size section sits the workflow's own
knob block, built from the "knobs" list in its node.json. Nothing in here is
specific to one model: to add a model, add a workflow folder (see README).
"""

import hashlib
import os
import random
import re
import subprocess
import sys
import tempfile

import nuke

from . import comfy_client, jobs, workflows
from .comfy_client import ComfyError

DEFAULT_HOST = os.environ.get("COMFY_HOST", comfy_client.DEFAULT_HOST)
CALL = "import compai; compai.%s(nuke.thisNode())"

# Tried in order against the Write/Read colorspace knob. Covers nuke-default,
# ACES 1.x and OCIO v2 / ACES 1.3 style configs. Override on the Settings tab.
SRGB_CANDIDATES = ["sRGB", "Output - sRGB", "sRGB - Display",
                   "sRGB Encoded Rec.709 (sRGB)", "sRGB - Texture",
                   "Utility - sRGB - Texture", "srgb_tx"]

# # Where the generation size comes from. Saved scripts store the text, so
# # never rename these.
SIZE_INPUT = "first input"
SIZE_INPUT_MP = "first input at megapixels"
SIZE_FORMAT = "format"
SIZE_FORMAT_MP = "format at megapixels"
# # How the first input is made the generation's shape, the Reformat resize
# # that does it, and the one that undoes it on the result.
FIT_MODES = ("crop", "pad", "stretch")
_FIT_RESIZE = {"crop": "fill", "pad": "fit", "stretch": "distort"}
_UNFIT_RESIZE = {"crop": "fit", "pad": "fill", "stretch": "distort"}
WARN_COLOR = "#e8a33d"


# --------------------------------------------------------------------------
# Menu and node creation
# --------------------------------------------------------------------------

def add_menu():
    """One entry per installed workflow, under Comfy in the node menu. Safe
    to call again: an existing Comfy menu is emptied and refilled in place,
    so reload picks up new, renamed and removed workflows."""
    nodes = nuke.menu("Nodes")
    menu = nodes.findItem("Comfy")
    if menu is not None and hasattr(menu, "clearMenu"):    # a Menu, not a command
        menu.clearMenu()
    else:
        icon = os.path.join(os.path.dirname(__file__), "claude_node_icon.png")
        menu = nodes.addMenu(name="Comfy", icon=icon)
    for name in workflows.names():
        try:
            label = workflows.load(name).label
        except ComfyError as e:
            print(">> compai: skipping workflow '%s': %s" % (name, e))
            continue
        # "/" in a command name makes a submenu, so keep it out of labels
        menu.addCommand(label.replace("/", "-"),
                        "import compai; compai.create(%r)" % name)
    # utility nodes, not workflows ("/" makes the submenu)
    menu.addCommand("Utility/CompAI Crop", "import compai; compai.create_crop()")
    menu.addCommand("Utility/CompAI Uncrop",
                    "import compai; compai.create_uncrop()")
    # for trying code changes without a restart; compai itself first, so a
    # new __init__ decides what else reloads
    menu.addSeparator()
    menu.addCommand("Reload CompAI",
                    "import importlib, compai; importlib.reload(compai).reload()")


def create(name):
    try:
        wf = _load_checked(name)
    except ComfyError as e:
        nuke.message(str(e))
        return None

    g = nuke.createNode("Group", inpanel=False)
    assert isinstance(g, nuke.Group)
    g.setName(wf.node_name + "1")
    if wf.spec.get("tile_color"):
        g["tile_color"].setValue(int(wf.spec["tile_color"], 16))

    g.begin()
    if wf.image_inputs is not None:    # named inputs: all there from the start
        for i, item in enumerate(wf.image_inputs, start=1):
            _add_input_chain(i, label=item["name"])
    elif wf.max_images:
        _add_input_chain(1)            # more appear as inputs get connected
    if wf.max_videos:
        _add_video_chain(1)
    _set_colorspace(_add_output_chain(), "")
    g.end()
    g["knobChanged"].setValue("import compai; compai.on_knob_changed()")

    knobs = [nuke.Tab_Knob("comfy", "Comfy")]
    knobs += _prompt_knobs(wf)
    knobs += _seed_knobs()
    knobs += _workflow_knobs(wf, _server_info(wf, DEFAULT_HOST))
    knobs += _size_knobs(wf)
    knobs += _output_knobs(wf)
    knobs += _action_knobs()
    knobs += _results_knobs()
    knobs += _settings_knobs(wf)
    for knob in knobs:
        g.addKnob(knob)

    _refresh(g)
    return g


def _load_checked(name):
    wf = workflows.load(name)
    problems = workflows.validate(wf)
    if problems:
        raise ComfyError("Workflow '%s' is not usable:\n- %s"
                         % (name, "\n- ".join(problems)))
    return wf


# --------------------------------------------------------------------------
# Internals of the group
# --------------------------------------------------------------------------

def _add_output_chain():
    """Read -> Reformat -> Output. Returns the Read. The Reformat only acts
    when 'reformat result' is on; otherwise the result passes through raw."""
    read = nuke.nodes.Read(name="ComfyRead")
    read["before"].setValue("hold")
    read["after"].setValue("hold")
    read["on_error"].setValue("black")
    reformat = nuke.nodes.Reformat(name="ToTarget", inputs=[read])
    reformat["resize"].setValue("fill")
    reformat["filter"].setValue("Lanczos4")
    reformat["black_outside"].setValue(True)
    reformat["format"].setExpression("parent.target_format")
    reformat["pbb"].setValue(True)
    reformat["disable"].setExpression("!parent.reformat_output")
    nuke.nodes.Output(inputs=[reformat])
    return read


def _add_input_chain(i, colorspace="", label=None):
    """imgN -> prepN (scale to fill the size for Comfy, crop the overflow)
    -> writeN (sRGB PNG, run on demand). The Input's name is what shows on
    the node's pipe, so a named input (first, last) uses its name."""
    inp = nuke.nodes.Input(name=label or "img%d" % i)
    prep = nuke.nodes.Reformat(name="prep%d" % i, inputs=[inp])
    prep["type"].setValue("to box")
    prep["box_fixed"].setValue(True)
    prep["resize"].setValue("fill")
    prep["filter"].setValue("Lanczos4")
    prep["black_outside"].setValue(True)
    w = nuke.nodes.Write(name="write%d" % i, inputs=[prep])
    w["file_type"].setValue("png")
    w["channels"].setValue("rgb")
    if "datatype" in w.knobs():
        w["datatype"].setValue("8 bit")
    if "create_directories" in w.knobs():
        w["create_directories"].setValue(True)
    w["disable"].setValue(True)        # only enabled while we execute it
    _set_colorspace(w, colorspace)


def _add_video_chain(n, colorspace=""):
    """vidN -> vprepN (scale to fill, crop) -> vwriteN (ProRes .mov, run on
    demand over a frame range)."""
    inp = nuke.nodes.Input(name="vid%d" % n)
    prep = nuke.nodes.Reformat(name="vprep%d" % n, inputs=[inp])
    prep["type"].setValue("to box")
    prep["box_fixed"].setValue(True)
    prep["resize"].setValue("fill")
    prep["filter"].setValue("Lanczos4")
    prep["black_outside"].setValue(True)
    w = nuke.nodes.Write(name="vwrite%d" % n, inputs=[prep])
    w["file_type"].setValue("mov")
    w["channels"].setValue("rgb")
    knobs = w.knobs()
    if "mov64_codec" in knobs:
        w["mov64_codec"].setValue("appr")
    if "mov_prores_codec_profile" in knobs:
        w["mov_prores_codec_profile"].setValue("ProRes 4:2:2 10-bit")
    if "create_directories" in knobs:
        w["create_directories"].setValue(True)
    w["disable"].setValue(True)        # only enabled while we execute it
    _set_colorspace(w, colorspace)


RANGE_INPUT = "input's own range"
RANGE_CLAMPED = "input's range, capped to output length"
RANGE_PROJECT = "project range"
RANGE_CUSTOM = "custom"


# The two kinds of pipe a node can have. Each kind grows on its own, so
# they end up interleaved on the node (img1, vid1, img2 ...); the Input
# node's name is what tells them apart, never its position.
IMG, VID = "img", "vid"
_CHAIN = {IMG: ("write%d", "prep%d", "img%d"),
          VID: ("vwrite%d", "vprep%d", "vid%d")}


def _pipes(node, kind):
    """This node's inputs of one kind as [(n, index)], in slot order. n is
    the 1-based slot (img2 -> 2); index is where the pipe sits among the
    group's inputs. Named image inputs (first, last) count in the order
    node.json lists them."""
    wf = _workflow(node)
    named = {}
    if kind == IMG and wf is not None and wf.image_inputs is not None:
        named = {item["name"]: i
                 for i, item in enumerate(wf.image_inputs, start=1)}
    found = []
    with node:
        for inp in nuke.allNodes("Input"):
            m = re.match(r"^%s(\d+)$" % kind, inp.name())
            n = int(m.group(1)) if m else named.get(inp.name())
            if n:
                found.append((n, int(inp["number"].value())))
    return sorted(found)


def _connected(node, kind):
    return [(n, i) for n, i in _pipes(node, kind) if node.input(i) is not None]


def _sync_inputs(node, kind, limit):
    """Keep this kind's connections packed into its first pipes with exactly
    one free pipe after them, up to the workflow's limit, the way Merge
    does. Pulling a middle input moves the later ones down a place."""
    pipes = _pipes(node, kind)
    feeds = [node.input(i) for _, i in pipes if node.input(i) is not None]
    for slot, (_, index) in enumerate(pipes):
        feed = feeds[slot] if slot < len(feeds) else None
        if node.input(index) is not feed:
            node.setInput(index, feed)
    want = min(limit, len(feeds) + 1)
    have = len(pipes)
    colorspace = node["png_colorspace"].value().strip()
    with node:
        for n in range(have + 1, want + 1):
            (_add_input_chain if kind == IMG else _add_video_chain)(n, colorspace)
        for n in range(have, want, -1):
            for name in _CHAIN[kind]:
                nuke.delete(nuke.toNode(name % n))
    if have > want:
        _compact_inputs(node)


def _compact_inputs(node):
    """Deleting an Input that isn't the last leaves a dead, unnamed pipe on
    the node. Renumber the remaining Inputs 0..N-1 and reconnect each to
    what it had."""
    with node:
        inputs = sorted(nuke.allNodes("Input"),
                        key=lambda n: n["number"].value())
    numbers = [int(n["number"].value()) for n in inputs]
    if numbers == list(range(len(inputs))):
        return
    feeds = [node.input(i) for i in numbers]
    for i in range(max(numbers), -1, -1):
        node.setInput(i, None)
    for i, inp in enumerate(inputs):
        inp["number"].setValue(i)
    for i, feed in enumerate(feeds):
        node.setInput(i, feed)


# --------------------------------------------------------------------------
# Standard knobs: every node gets these, whatever the workflow
# --------------------------------------------------------------------------

def _prompt_knobs(wf):
    prompt = nuke.Multiline_Eval_String_Knob("prompt", "prompt")
    if wf.max_images:
        prompt.setTooltip("Edit instruction. With several inputs you can "
                          "refer to them in order, e.g. 'put the jacket from "
                          "image 2 on the person in image 1'.")
    return [prompt]


def _seed_knobs():
    seed = nuke.Int_Knob("seed", "seed")
    seed.setValue(1)
    seed.setFlag(nuke.STARTLINE)
    rand = nuke.Boolean_Knob("random_seed", "new seed each run")
    rand.setValue(True)
    rand.clearFlag(nuke.STARTLINE)
    return [seed, rand]


def _size_knobs(wf):
    takes_inputs = bool(wf.max_images or wf.max_videos)
    modes = [SIZE_FORMAT, SIZE_FORMAT_MP]
    if takes_inputs:
        modes = [SIZE_INPUT, SIZE_INPUT_MP] + modes
    follow = bool(wf.max_images and wf.match_format)
    clip = bool(wf.spec.get("length"))     # the workflow makes a video
    mode = nuke.Enumeration_Knob("size_mode", "size", modes)
    # # An edit is made at its input's own size, to go back over it. A video
    # # model takes far fewer pixels than a plate has, so a clip scales.
    if not follow:
        mode.setValue(SIZE_FORMAT_MP)
    else:
        mode.setValue(SIZE_INPUT_MP if clip else SIZE_INPUT)
    mode.setTooltip(
        "Where the generation size comes from. Both sides are always "
        "snapped to multiples of %d, the model's grid.\n\n"
        "first input: the first input's own size. Feed it from a CompAI "
        "Crop and it is used exactly, with nothing resampled.\n\n"
        "first input at megapixels: the first input's aspect, scaled to "
        "the megapixels below.\n\n"
        "format: the format's own size.\n\n"
        "format at megapixels: the format's aspect, scaled to the "
        "megapixels below.\n\n"
        "With no input connected, the first input modes use the format."
        % wf.multiple if takes_inputs else
        "Where the generation size comes from. Both sides are always "
        "snapped to multiples of %d, the model's grid.\n\n"
        "format: the format's own size.\n\n"
        "format at megapixels: the format's aspect, scaled to the "
        "megapixels below." % wf.multiple)
    fmt = nuke.Format_Knob("target_format", "format")
    fmt.setTooltip("The format the size comes from in the format modes. In "
                   "the first input modes it shows the first input's format "
                   "and can't be changed.")
    mp = nuke.Double_Knob("megapixels", "megapixels")
    mp.setRange(*wf.megapixels_range)
    mp.setValue(wf.megapixels)
    mp.setTooltip("Generation budget in the 'at megapixels' modes: the image "
                  "is generated at about this many megapixels. The slider "
                  "covers what %s is made for (%g-%g MP)."
                  % (wf.label, wf.megapixels_range[0], wf.megapixels_range[1]))
    knobs = [nuke.Text_Knob("div_size", ""), mode, fmt, mp]
    if _fits_inputs(wf):
        fit = nuke.Enumeration_Knob("input_fit", "input fit", list(FIT_MODES))
        fit.setTooltip(
            "How the first input is made the generation's shape. In the "
            "first input modes that only takes up the rounding to the grid "
            "(under half a grid step); in the format modes it can be a "
            "real change of aspect.\n\n"
            "crop: scale to fill and cut off the overflow. Nothing is "
            "distorted, but a sliver at two edges isn't sent, and comes back "
            "black with 'resize result back'.\n\n"
            "pad: scale to fit and fill the rest with black. Everything is "
            "sent; the model sees black bars, which are cut off again on the "
            "way back.\n\n"
            "stretch: squash to the shape. Everything is sent and comes back "
            "exactly in place; the model sees it slightly distorted.\n\n"
            "Other inputs go at their own aspect and get the same treatment "
            "for their own rounding. An input already at the size it is "
            "sent at is never resampled.")
        knobs.append(fit)
    reformat = nuke.Boolean_Knob("reformat_output", "resize result back")
    reformat.setValue(follow and not clip)
    reformat.setTooltip(
        "On: the result is resized to the first input's size (first input "
        "modes, undoing the input fit so it lines up with the input) or to "
        "the format (format modes, scaled to fill and cropped).\n"
        "Off: the result comes out raw, at the size it was generated.")
    reformat.setFlag(nuke.STARTLINE)
    knobs += [reformat, nuke.Text_Knob("gen_size", "generate at", "")]
    if wf.max_images or wf.max_videos:
        knobs.append(nuke.Text_Knob("inputs_info", "inputs", ""))
    if wf.max_videos:
        modes = [RANGE_INPUT, RANGE_PROJECT, RANGE_CUSTOM]
        if wf.spec.get("length"):
            modes.insert(1, RANGE_CLAMPED)
        rng = nuke.Enumeration_Knob("video_range", "video frames", modes)
        rng.setTooltip(
            "Which frames of each video input are rendered and sent. The "
            "'sending' line below shows the result.\n\n"
            "input's own range: the frame range of whatever is plugged in, "
            "wherever that sits in time. A clip on frames 1-50 sends 1-50 "
            "even in a 1001-1025 script; put a TimeOffset before the node "
            "and it sends the same 50 frames from their new position.\n\n"
            "input's range, capped to output length: the same, but no more "
            "frames than the video being generated (duration x fps), "
            "counted from the input's first frame.\n\n"
            "project range: the script's frame range, read from the input "
            "at those frames. If the clip doesn't exist there (frames 1-50 "
            "in a 1001-1025 script) you send its held last frame over and "
            "over; line it up with a TimeOffset first.\n\n"
            "custom: the two frame numbers alongside, read from the input "
            "at those frames.\n\n"
            "Videos are sent as ProRes, sized like image inputs (see "
            "'input fit').")
        first = nuke.Int_Knob("video_first", "")
        first.clearFlag(nuke.STARTLINE)
        last = nuke.Int_Knob("video_last", "")
        last.clearFlag(nuke.STARTLINE)
        knobs += [rng, first, last,
                  nuke.Text_Knob("video_info", "sending", "")]
    return knobs


def _output_knobs(wf):
    out = nuke.File_Knob("output_dir", "output dir")
    out.setValue("[getenv SHOT_ROOT]/gen")
    name = nuke.String_Knob("out_name", "name")
    name.setValue(wf.spec.get("out_name")
                  or ("edit" if wf.max_images else "gen"))
    return [nuke.Text_Knob("div_output", ""), out, name]


def _action_knobs():
    gen = nuke.PyScript_Knob("generate", "  Generate  ", CALL % "on_generate")
    gen.setFlag(nuke.STARTLINE)
    return [nuke.Text_Knob("div_actions", ""), gen,
            nuke.PyScript_Knob("cancel", "Cancel", CALL % "on_cancel"),
            nuke.PyScript_Knob("reuse_seed", "Reuse last seed",
                               CALL % "on_reuse_seed"),
            nuke.Text_Knob("status", "status", "idle"), _create_read_knob(),
            _open_folder_knob()]


def _create_read_knob():
    knob = nuke.PyScript_Knob("create_read", "Create Read",
                              CALL % "on_create_read")
    knob.setTooltip("Make a Read node of the current result next to this "
                    "node, so it stays in the script when you generate again. "
                    "It reads the raw generated file.")
    knob.setFlag(nuke.STARTLINE)
    return knob


def _open_folder_knob():
    knob = nuke.PyScript_Knob("open_folder", "Open Folder",
                              CALL % "on_open_folder")
    knob.setTooltip("Open the output dir, where the results go, in the "
                    "system file browser.")
    knob.clearFlag(nuke.STARTLINE)
    return knob


def _results_knobs():
    used = nuke.Multiline_Eval_String_Knob("used_prompt", "used prompt")
    used.setTooltip("The prompt that actually reached the image model.")
    return [nuke.Tab_Knob("results", "Results"),
            nuke.Text_Knob("last_file", "last file", ""),
            nuke.Int_Knob("last_seed", "last seed"), used]


def _settings_knobs(wf):
    name = nuke.String_Knob("comfy_workflow", "workflow")
    name.setValue(wf.name)
    name.setTooltip("The installed workflow this node runs (a folder in "
                    "nuke_plugin/workflows). Set when the node is created.")
    name.setEnabled(False)
    host = nuke.String_Knob("host", "comfy host")
    host.setValue(DEFAULT_HOST)
    timeout = nuke.Int_Knob("timeout", "timeout (min)")
    timeout.setValue(max(1, wf.timeout // 60))
    timeout.setTooltip("Give up on a generation after this many minutes. "
                       "Raise it for long, high-quality runs. Changing it "
                       "doesn't affect a job that is already running.")
    knobs = [nuke.Tab_Knob("settings", "Settings"), name, host, timeout]
    if wf.max_images or wf.max_videos:
        mode = nuke.Enumeration_Knob("input_mode", "image transfer",
                                     ["auto", "path", "upload"])
        mode.setTooltip("path: Comfy reads the PNGs where Nuke wrote them (needs "
                        "the NukeLoadImagePath custom node and a shared disk).\n"
                        "upload: copy them into Comfy's input dir.\n"
                        "auto: path if the custom node is installed.")
        cs = nuke.String_Knob("png_colorspace", "PNG colorspace", "")
        cs.setTooltip("Colorspace for the PNGs sent to Comfy and the result read "
                      "back. Empty = first sRGB match in the current OCIO config.")
        temp = nuke.Boolean_Knob("temp_inputs", "temporary input images")
        temp.setTooltip("Off: the files sent to Comfy are kept next to the "
                        "result, so the run can be reopened in ComfyUI any "
                        "time.\nOn: they are written to one folder per "
                        "output dir in the system temp folder instead, which "
                        "the system empties on reboot and sweeps of old "
                        "files. They last long enough to check a run in "
                        "ComfyUI now, but not for good.")
        temp.setFlag(nuke.STARTLINE)
        instant = nuke.Boolean_Knob("instant_cleanup", "instant cleanup")
        instant.setTooltip("With temporary input images on: delete the files "
                           "a run wrote as soon as it ends, instead of "
                           "leaving them for the system to clear. Off while "
                           "reuse existing input images is on.")
        instant.clearFlag(nuke.STARTLINE)
        reuse = nuke.Boolean_Knob("reuse_inputs", "reuse existing input images")
        reuse.setTooltip(
            "Every input file is named after what it is, e.g. "
            "edit_in1_CompAICrop1_f1001_736x608.png or "
            "edit_vid1_Read2_f1001-1096_896x480_24fps.mov (slot, the node "
            "plugged in, frame or range, size sent).\n\n"
            "Off: every run writes its inputs afresh, replacing a file of "
            "the same name.\n\n"
            "On: a run that finds that file already there sends it again "
            "instead of rendering it. Saves time, and especially video "
            "renders, while you work on the prompt.\n\n"
            "Careful: a change upstream that keeps the same node, frame and "
            "size is not seen, and the old file is sent. Turn this off for "
            "one run after changing the input.")
        reuse.setFlag(nuke.STARTLINE)
        knobs += [mode, cs, temp, instant, reuse]
    return knobs


# --------------------------------------------------------------------------
# Workflow knobs: the block that differs per workflow, from node.json
# --------------------------------------------------------------------------

def _workflow_knobs(wf, info):
    if not wf.knobs:
        return []
    knobs = [nuke.Text_Knob("div_workflow", "")]
    last_server_choice = None
    for spec in wf.knobs:
        knob = _workflow_knob(wf, spec, info)
        if spec.get("tooltip"):
            knob.setTooltip(spec["tooltip"])
        knobs.append(knob)
        if spec.get("options") == "server":
            last_server_choice = knob
    if last_server_choice is not None:
        refresh = nuke.PyScript_Knob("refresh_choices", "refresh",
                                     CALL % "on_refresh_choices")
        refresh.setTooltip("Re-read the available options from ComfyUI, "
                           "e.g. after installing a model.")
        knobs.insert(knobs.index(last_server_choice) + 1, refresh)
    return knobs


def _workflow_knob(wf, spec, info):
    name, kind = spec["name"], spec["type"]
    label = spec.get("label", name.replace("_", " "))
    default = workflows.knob_default(wf, spec)
    if kind == "bool":
        knob = nuke.Boolean_Knob(name, label)
        knob.setFlag(nuke.STARTLINE)
        knob.setValue(bool(default))
    elif kind == "int":
        knob = nuke.Int_Knob(name, label)
        knob.setValue(int(default))
    elif kind == "float":
        knob = nuke.Double_Knob(name, label)
        if spec.get("range"):
            knob.setRange(*spec["range"])
        knob.setValue(float(default))
        if spec.get("expression"):     # e.g. fps following root.fps
            knob.setExpression(spec["expression"])
    elif kind == "choice":
        knob = nuke.Enumeration_Knob(name, label,
                                     workflows.choice_options(wf, spec, info))
        knob.setValue(str(default))
    else:
        knob = nuke.String_Knob(name, label)
        knob.setValue(str(default))
    return knob


def _server_info(wf, host):
    """/object_info for the classes behind this workflow's server-driven
    choice knobs. Empty if there are none or Comfy isn't reachable; the
    knobs then offer just their default until 'refresh' is pressed."""
    info = {}
    client = comfy_client.ComfyClient(host)
    for spec in wf.knobs:
        if spec.get("options") != "server":
            continue
        cls = workflows.server_class(wf, spec)
        if cls not in info:
            try:
                info.update(client.object_info(cls, timeout=3))
            except (OSError, ValueError):
                return {}
    return info


# --------------------------------------------------------------------------
# Callbacks
# --------------------------------------------------------------------------

_IN_REFRESH = False


def on_knob_changed():
    node, knob = nuke.thisNode(), nuke.thisKnob()
    name = knob.name()
    if _IN_REFRESH:            # ignore knobChanged fired by our own setValue
        return
    try:
        node.name()
    except ValueError:         # closing a script fires inputChange on nodes
        return                 # that are already gone (17.1)
    if name == "png_colorspace":
        with node:
            for n in nuke.allNodes("Write") + nuke.allNodes("Read"):
                _set_colorspace(n, knob.value().strip())
    if name == "inputChange" and node.knob("inputs_info") is not None:
        wf = _workflow(node)           # None if gone: leave the inputs alone
        if wf is not None:
            _guarded(_sync_all_inputs, node, wf)
    if name in ("size_mode", "target_format", "megapixels", "input_fit",
                "temp_inputs", "reuse_inputs", "video_range", "reformat_output",
                "inputChange", "showPanel"):
        _refresh(node)
    elif node.knob("video_info") is not None:
        wf = _workflow(node)           # duration / fps change what is sent
        if wf is not None and name in (wf.spec.get("length") or {}).values():
            _refresh(node)
    if name == "showPanel":
        jobs.release_stale_lock(node)


def on_reuse_seed(node):
    node["seed"].setValue(node["last_seed"].value())
    node["random_seed"].setValue(False)


def on_create_read(node):
    with node:
        source = nuke.toNode("ComfyRead")
        path = source["file"].value()
        colorspace = source["colorspace"].value()
        frame_mode, frame = source["frame_mode"].value(), source["frame"].value()
    if not path:
        nuke.message("Nothing generated yet.")
        return None
    with node.parent():                # beside the group, not inside it
        read = nuke.nodes.Read()
        read["file"].fromUserText(path)
        read["colorspace"].setValue(colorspace)
        read["frame_mode"].setValue(frame_mode)     # a clip keeps its start frame
        read["frame"].setValue(frame)
        read.setXYpos(node.xpos() + 120, node.ypos())
    return read


def on_open_folder(node):
    folder = _output_dir(node)
    if not os.path.isdir(folder):
        nuke.message("%s doesn't exist yet. It is made by the first "
                     "generation." % folder)
        return
    _open_in_file_browser(folder)


def _open_in_file_browser(folder):
    if sys.platform.startswith("win"):
        os.startfile(folder)
        return
    # # Nuke's own library and Python paths break the system's file browser
    # # on Linux, so it is started without them.
    env = {k: v for k, v in os.environ.items()
           if k not in ("LD_LIBRARY_PATH", "PYTHONPATH", "PYTHONHOME",
                        "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH")}
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, folder], env=env, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def on_refresh_choices(node):
    try:
        wf = _load_checked(node["comfy_workflow"].value())
    except ComfyError as e:
        nuke.message(str(e))
        return
    info = _server_info(wf, _host(node))
    if not info:
        nuke.message("ComfyUI not reachable at %s." % _host(node))
        return
    for spec in wf.knobs:
        knob = node.knob(spec["name"])
        if spec.get("options") != "server" or knob is None:
            continue
        current = knob.value()
        options = workflows.choice_options(wf, spec, info)
        if current not in options:      # keep what the script was saved with
            options.insert(0, current)
        knob.setValues(options)
        knob.setValue(current)


def on_generate(node):
    if jobs.is_busy(node):
        return
    try:
        wf = _load_checked(node["comfy_workflow"].value())
    except ComfyError as e:
        nuke.message(str(e))
        return

    # Gather everything on the main thread - no knob access from the worker.
    values = {"prompt": node["prompt"].value().strip()}
    if "prompt" in wf.bind and not values["prompt"]:
        nuke.message("Enter a prompt first.")
        return
    for spec in wf.knobs:              # a node made before a knob was added
        knob = node.knob(spec["name"])  # just runs with that knob's default
        if knob is not None:
            values[spec["name"]] = knob.value()

    images_in = _connected(node, IMG) if wf.max_images else []
    videos_in = _connected(node, VID) if wf.max_videos else []
    for got, need, what in ((images_in, wf.min_images if wf.max_images else 0,
                             "image"),
                            (videos_in, wf.min_videos, "video")):
        if len(got) < need:
            nuke.message("Connect at least %d %s input%s."
                         % (need, what, "" if need == 1 else "s"))
            return
    ranges = []
    for n, index in videos_in:
        first, last = _video_range(node, index)
        if last < first:
            nuke.message("vid%d: the frame range %d-%d is empty."
                         % (n, first, last))
            return
        if last - first + 1 > MAX_VIDEO_FRAMES and not nuke.ask(
                "vid%d is %d frames (%d-%d). That is a lot to render and "
                "send; video models usually take a few hundred at most.\n\n"
                "Send it anyway?" % (n, last - first + 1, first, last)):
            return
        ranges.append((first, last))

    _refresh(node)
    w, h = _generation_size(node)
    top = wf.megapixels_range[1]
    if w * h / 1024.0 ** 2 > top and not nuke.ask(
            "This will generate at %d x %d (%.1f MP), above the %g MP %s is "
            "made for. It may be very slow or run out of memory.\n\n"
            "Generate anyway?" % (w, h, w * h / 1024.0 ** 2, top, wf.label)):
        return
    if node["random_seed"].value():
        node["seed"].setValue(random.randint(0, 2**31 - 1))
    values["seed"] = int(node["seed"].value())
    values["width"], values["height"] = _generation_size(node)
    out_path = _next_output_path(node)
    params = dict(name=wf.name, values=values, out_path=out_path,
                  host=_host(node))
    if node.knob("timeout") is not None and node["timeout"].value() > 0:
        params["timeout"] = int(node["timeout"].value()) * 60
    summary = "%dx%d, seed %d..." % (values["width"], values["height"],
                                     values["seed"])

    cleanup, note = None, ""
    if images_in or videos_in:
        # Write the inputs on the main thread: images at the current frame,
        # videos over their range. Numbered slots are packed (img1 + img3 ->
        # slots 1, 2); named inputs keep their own place, with None for the
        # ones not connected.
        # Each file is named after what it is (slot, upstream node, frame or
        # range, size), so with reuse on a later run can find it again.
        frame, fps = nuke.frame(), nuke.root()["fps"].value()
        reuse = _is_on(node, "reuse_inputs")
        in_dir = os.path.dirname(out_path)
        if _is_on(node, "temp_inputs"):
            in_dir = _temp_inputs_dir(node)
        written, reused = [], 0
        named = wf.image_inputs is not None
        images = [None] * wf.max_images if named else []
        uploads = list(images)         # stable per-node names in Comfy's input
        videos, video_uploads = [], []
        try:
            for slot, (n, index) in enumerate(images_in, start=1):
                tag = wf.image_inputs[n - 1]["name"] if named else "in%d" % slot
                w, h = _sent_size(node, index, wf.resize_inputs)
                path = os.path.join(in_dir, "%s_f%d_%dx%d.png" % (
                    _input_stem(node, tag, index), frame, w, h))
                if _make_input(path, reuse, lambda part: _write_input(
                        node, n, index, part, frame)):
                    reused += 1
                else:
                    written.append(path)
                upload = "%s_%s.png" % (node.name(), tag)
                if named:
                    images[n - 1], uploads[n - 1] = path, upload
                else:
                    images.append(path)
                    uploads.append(upload)
            for slot, ((n, index), (first, last)) in enumerate(
                    zip(videos_in, ranges), start=1):
                tag = "vid%d" % slot
                w, h = _sent_size(node, index)
                path = os.path.join(in_dir, "%s_f%d-%d_%dx%d_%sfps.mov" % (
                    _input_stem(node, tag, index), first, last, w, h,
                    ("%.3f" % fps).rstrip("0").rstrip(".")))
                if _make_input(path, reuse, lambda part: _write_video(
                        node, n, index, part, first, last, fps)):
                    reused += 1
                else:
                    written.append(path)
                videos.append(path)
                video_uploads.append("%s_%s.mov" % (node.name(), tag))
        except Exception as e:
            nuke.message("Failed writing inputs:\n%s" % e)
            return
        if _is_on(node, "temp_inputs") and _is_on(node, "instant_cleanup") \
                and not reuse:
            cleanup = written          # removed when the run ends
        refs = []
        if images_in:
            params.update(images=images, upload_names=uploads,
                          input_mode=node["input_mode"].value())
            refs.append("%d image(s) at frame %d" % (len(images_in), frame))
        if videos:
            params.update(videos=videos, video_upload_names=video_uploads)
            refs.append("%d video(s)" % len(videos))
        if reused:
            refs.append("%d reused" % reused)
            note = "  (%d of %d input%s reused)" % (
                reused, len(images_in) + len(videos),
                "" if len(images_in) + len(videos) == 1 else "s")
        summary = "%s, %s" % (", ".join(refs), summary)
    jobs.start(node, workflows.generate, params, "queued " + summary, cleanup,
               note)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _workflow(node):
    """The node's workflow, or None if it can't be loaded. Cached, so this
    is cheap enough for knobChanged."""
    try:
        return workflows.load_cached(node["comfy_workflow"].value())
    except ComfyError:
        return None


def _multiple(node):
    wf = _workflow(node)
    return wf.multiple if wf is not None else 16


def _host(node):
    return node["host"].value().strip() or DEFAULT_HOST


def _fits_inputs(wf):
    """Whether the node resizes what it sends (and so has 'input fit').
    Reference images go as they are; videos are always resized."""
    return bool(wf.max_videos or (wf.max_images and wf.resize_inputs))


def _follows_input(node):
    return node["size_mode"].value() in (SIZE_INPUT, SIZE_INPUT_MP)


def _uses_megapixels(node):
    return node["size_mode"].value() in (SIZE_INPUT_MP, SIZE_FORMAT_MP)


def _fit(node):
    """The input fit; nodes that send nothing resized have no knob."""
    knob = node.knob("input_fit")
    return knob.value() if knob is not None else "crop"


def _frame_input(node):
    """Index of the first input: the first connected image, else the first
    connected video. None if nothing is connected."""
    for kind in (IMG, VID):
        found = _connected(node, kind)
        if found:
            return found[0][1]
    return None


def _generation_size(node):
    """(w, h) to generate at, from target_format (which _refresh keeps on
    the first input in the first input modes)."""
    f = node["target_format"].value()
    tw = f.width() * f.pixelAspect()   # square up anamorphic formats
    if _uses_megapixels(node):
        return comfy_client.generation_size(tw, f.height(),
                                            node["megapixels"].value(),
                                            _multiple(node))
    return comfy_client.snap_size(tw, f.height(), _multiple(node))


def _output_dir(node):
    raw = node["output_dir"].value().strip()
    d = (node["output_dir"].evaluate() or "").strip()
    unsaved = nuke.root().name() in ("", "Root")
    # Only fall back when the knob can't resolve to a real absolute path
    if not d or not os.path.isabs(d) or (unsaved and "root.name" in raw):
        d = os.path.join(os.path.expanduser("~"), "Documents", "comfy_nuke")
    return os.path.normpath(d)


def _out_name(node):
    return re.sub(r"[^\w\-]+", "_", node["out_name"].value().strip()) or "gen"


def _next_output_path(node):
    out_dir = _output_dir(node)
    name = _out_name(node)
    # any extension: results may be .png, .mp4, .mov, plus the .json sidecar
    pattern = re.compile(r"^%s_v(\d{3,})\.\w+$" % re.escape(name))
    existing = []
    if os.path.isdir(out_dir):
        for f in os.listdir(out_dir):
            m = pattern.match(f)
            if m:
                existing.append(int(m.group(1)))
    version = max(existing) + 1 if existing else 1
    # .png is a placeholder; the run saves with whatever Comfy produced
    return os.path.join(out_dir, "%s_v%03d.png" % (name, version))


MAX_VIDEO_FRAMES = 400      # ask before rendering and sending more than this


def _input_size(node, index, resize=True):
    """(w, h) an input should be sent at, and whether it is already exactly
    that, in which case it must not be resampled. The first input is sent at
    the generation size; the others at their own aspect, at the same pixel
    budget."""
    f = node.input(index).format()
    gw, gh = _generation_size(node)
    if index == _frame_input(node):
        w, h = gw, gh
    else:
        budget = node["megapixels"].value() if _uses_megapixels(node) \
            else gw * gh / 1024.0 ** 2
        w, h = comfy_client.generation_size(f.width() * f.pixelAspect(),
                                            f.height(), budget, _multiple(node))
    exact = (f.width(), f.height(), f.pixelAspect()) == (w, h, 1)
    return w, h, exact or not resize


def _is_on(node, name):
    knob = node.knob(name)
    return knob is not None and bool(knob.value())


def _sent_size(node, index, resize=True):
    """(w, h) the input at index is sent at, as _write_input and
    _write_video write it, known without rendering."""
    w, h, as_is = _input_size(node, index, resize)
    if as_is:
        f = node.input(index).format()
        return f.width(), f.height()
    return w, h


def _input_stem(node, tag, index):
    """Start of an input file's name: output name, slot, upstream node."""
    source = re.sub(r"[^\w\-]+", "_", node.input(index).name())
    return "%s_%s_%s" % (_out_name(node), tag, source)


def _make_input(path, reuse, write):
    """Write an input file to path with write(file), or with reuse on keep
    the one already there. True if it was reused. Written under a scratch
    name and moved into place, so a render that dies halfway never leaves a
    broken file to be reused."""
    if reuse and os.path.isfile(path):
        return True
    root, ext = os.path.splitext(path)
    part = "%s_writing%s" % (root, ext)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        write(part)
        os.replace(part, path)
    finally:
        if os.path.exists(part):
            os.remove(part)
    return False


def _temp_inputs_dir(node):
    """Temp folder for input files: one per output dir, so a later run can
    reuse them and two shots with the same names never share."""
    key = hashlib.md5(_output_dir(node).encode("utf-8")).hexdigest()[:10]
    return os.path.join(tempfile.gettempdir(), "compai_inputs", key)


def _write_input(node, n, index, path, frame):
    """Write image input n (the pipe at index) to path as a PNG."""
    wf = _workflow(node)
    w, h, as_is = _input_size(node, index,       # references go as they are
                              wf is None or wf.resize_inputs)
    with node:
        prep = nuke.toNode("prep%d" % n)
        prep["resize"].setValue(_FIT_RESIZE[_fit(node)])
        prep["box_width"].setValue(w)
        prep["box_height"].setValue(h)
        prep["disable"].setValue(as_is)    # already the right size: no resample
        write = nuke.toNode("write%d" % n)
        write["file"].setValue(path.replace("\\", "/"))
        write["disable"].setValue(False)
        try:
            nuke.execute(write, frame, frame)
        finally:
            write["disable"].setValue(True)


def _write_video(node, n, index, path, first, last, fps):
    """Write video input n over first..last to path as a ProRes .mov. Always
    resized like an image input: every frame costs memory in Comfy."""
    w, h, as_is = _input_size(node, index)
    with node:
        prep = nuke.toNode("vprep%d" % n)
        prep["resize"].setValue(_FIT_RESIZE[_fit(node)])
        prep["box_width"].setValue(w)
        prep["box_height"].setValue(h)
        prep["disable"].setValue(as_is)
        write = nuke.toNode("vwrite%d" % n)
        write["file"].setValue(path.replace("\\", "/"))
        if "mov64_fps" in write.knobs():
            write["mov64_fps"].setValue(fps)
        write["disable"].setValue(False)
        try:
            nuke.execute(write, first, last)
        finally:
            write["disable"].setValue(True)


def _video_range(node, index):
    """(first, last) frames to send for the video input at index. Frame
    numbers are the ones the input is read at."""
    mode = node["video_range"].value()
    if mode == RANGE_CUSTOM:
        return int(node["video_first"].value()), int(node["video_last"].value())
    if mode == RANGE_PROJECT:
        return int(nuke.root().firstFrame()), int(nuke.root().lastFrame())
    source = node.input(index)
    first, last = int(source.firstFrame()), int(source.lastFrame())
    frames = _output_frames(node) if mode == RANGE_CLAMPED else None
    if frames:
        last = min(last, first + frames - 1)
    return first, last


def _output_frames(node):
    """How many frames the node is set to generate (duration x fps), from
    the knobs node.json names under "length". None if it doesn't say."""
    wf = _workflow(node)
    length = wf.spec.get("length") if wf is not None else None
    if not length or node.knob(length["seconds"]) is None \
            or node.knob(length["fps"]) is None:
        return None
    return max(1, int(round(node[length["seconds"]].value()
                            * node[length["fps"]].value())))


def _sync_all_inputs(node, wf):
    if wf.image_inputs is None and wf.max_images:
        _sync_inputs(node, IMG, wf.max_images)
    if wf.max_videos:
        _sync_inputs(node, VID, wf.max_videos)


def _guarded(fn, *args):
    """Run fn with knobChanged re-entry switched off: our own setValue and
    setInput calls would otherwise call us back."""
    global _IN_REFRESH
    was, _IN_REFRESH = _IN_REFRESH, True
    try:
        fn(*args)
    finally:
        _IN_REFRESH = was


def _refresh(node):
    """Bring the derived knobs (matched format, size readout, input list) up
    to date."""
    _guarded(_do_refresh, node)


def _do_refresh(node):
    if node.knob("instant_cleanup") is not None:
        node["instant_cleanup"].setEnabled(_is_on(node, "temp_inputs")
                                           and not _is_on(node, "reuse_inputs"))
    if node.knob("video_range") is not None:
        custom = node["video_range"].value() == RANGE_CUSTOM
        node["video_first"].setEnabled(custom)
        node["video_last"].setEnabled(custom)
        if node.knob("video_info") is not None:
            lines = []
            for n, index in _connected(node, VID):
                first, last = _video_range(node, index)
                lines.append("vid%d: frames %d-%d (%d)"
                             % (n, first, last, max(0, last - first + 1)))
            node["video_info"].setValue(";  ".join(lines) or "no video connected")
    wf = _workflow(node)
    images = _connected(node, IMG)
    frame = _frame_input(node)
    follows = _follows_input(node)
    if follows and frame is not None:
        _set_format(node["target_format"], node.input(frame).format())
    node["target_format"].setEnabled(not (follows and frame is not None))
    node["megapixels"].setEnabled(_uses_megapixels(node))
    undo = follows and frame is not None and node.knob("input_fit") is not None
    with node:
        to_target = nuke.toNode("ToTarget")
        if to_target is not None:
            to_target["resize"].setValue(
                _UNFIT_RESIZE[_fit(node)] if undo else "fill")
    if node.knob("inputs_info") is not None:
        if wf is not None and wf.image_inputs is not None:
            parts = [wf.image_inputs[n - 1]["name"] for n, _ in images]
        else:
            parts = ["img%d" % n for n, _ in images]
        if parts and (wf is None or wf.image_inputs is None):
            parts = [", ".join(parts) + "  ->  slot(s) 1-%d" % len(parts)]
        videos = _connected(node, VID)
        if videos:
            parts.append(", ".join("vid%d" % n for n, _ in videos)
                         + "  ->  video slot(s) 1-%d" % len(videos))
        needed = wf is None or (wf.max_images and wf.min_images) \
            or wf.min_videos
        node["inputs_info"].setValue(
            ";  ".join(parts) if parts
            else "<font color=#e0a96c>none connected</font>" if needed
            else "none (optional)")
    w, h = _generation_size(node)
    f = node["target_format"].value()
    mp = w * h / 1024.0 ** 2
    text = "%d \u00d7 %d px \u00b7 %.2f MP" % (w, h, mp)
    if wf is not None:
        lo, hi = wf.megapixels_range
        if not lo <= mp <= hi:
            text += (" \u00b7 <font color='%s'>%s %s's %g\u2013%g MP</font>"
                     % (WARN_COLOR, "above" if mp > hi else "below",
                        wf.label, lo, hi))
    if follows and frame is None:
        text += " \u00b7 no input, from the format"
    if node["reformat_output"].value():
        text += "  \u2192  result %d \u00d7 %d" % (f.width(), f.height())
    node["gen_size"].setValue(text)


def _set_format(knob, fmt):
    """Point a Format_Knob at fmt. The knob only accepts the name of a
    registered format (a Format object is ignored with a warning), so an
    unnamed format, e.g. from a Crop or a to-box Reformat, is registered."""
    name = fmt.name()
    if not name:
        name = "comfy_%dx%d" % (fmt.width(), fmt.height())
        if fmt.pixelAspect() != 1:
            name += "_pa%g" % fmt.pixelAspect()
        nuke.addFormat("%d %d %g %s" % (fmt.width(), fmt.height(),
                                        fmt.pixelAspect(), name))
    knob.setValue(name)


def _set_colorspace(n, preferred):
    """Set a Read/Write colorspace knob to preferred, or the first sRGB match."""
    knob = n.knobs().get("colorspace")
    if knob is None:
        return None
    values = knob.values()
    # Entries depend on the config: a plain name, a "Family/Name" path, or
    # (OCIO v2, Nuke 16+) "name\tFamily/path\t\talias,alias", whose name is
    # the first field and the only part setValue accepts.
    def names(v):
        fields = v.split("\t")
        out = {fields[0], fields[0].split("/")[-1]}
        if len(fields) > 1:
            out.add(fields[1].split("/")[-1])
        if len(fields) > 3:
            out.update(a.strip() for a in fields[3].split(","))
        return out

    def match(name):
        for v in values:
            if name in names(v):
                return v.split("\t")[0]
        return None
    for name in ([preferred] if preferred else []) + SRGB_CANDIDATES:
        v = match(name)
        if v:
            try:
                knob.setValue(v)
            except Exception:
                knob.setValue(v.split("/")[-1])
            return v
    return None
