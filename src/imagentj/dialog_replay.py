"""
Record the human side of an interactive Fiji run, and play it back in a pipeline.

A Groovy script that asks the user something (GenericDialog, IJ.getNumber/getString,
waitForUser, a Yes/No prompt) or works on an image the user had open cannot run on
its own. When execute_script runs such a script inside a project, this module saves
what the user supplied:

  state.json + files   the open images the script reads — with their ROI, threshold,
                       display range and slice position — and the ROI Manager,
                       captured BEFORE the script starts;
  answers.json         every dialog the script opened, in order: the value of each
                       field and the button that closed it — plus, for a pause such
                       as waitForUser, the macro lines Fiji's Recorder wrote while it
                       was open: what the user did by hand before clicking OK.

Both halves are needed. Fiji's Recorder only sees work the user starts from the
Fiji interface (menu commands, ROI tools); it records nothing for a dialog a script
opens, its own or a plugin's reached through IJ.run (checked against ij 1.54p). The
dialogs are therefore read directly, and the Recorder covers the pauses.

The record lives in <project>/logs/replay/<script>/ and is kept only when the run
succeeds, replacing the previous one. pipeline_runner hands that folder to
groovy_worker (IMAGENTJ_REPLAY_DIR); the worker reopens the images as they were and
answers each dialog the moment it appears. A dialog that is not in the record is
left alone, so the worker's unattended monitor stops the step (_WindowMonitor in
script_tools) — nothing is ever guessed into a dialog.

The pipeline only runs on the original data, so replaying the exact answers repeats
the same analysis.

Module-level code is stdlib only: pipeline_export and pipeline_runner import the
helpers here without starting a JVM. Everything that touches Java imports it lazily.
"""

import hashlib
import json
import os
import re
import shutil
import threading
import time
import zipfile
from typing import Optional

REPLAY_DIR = os.path.join("logs", "replay")
ANSWERS = "answers.json"
STATE = "state.json"
META = "record.json"

# Reading any of these means the script works on what the user has open in Fiji.
_LIVE_MARKERS = ("windowmanager", "ij.getimage(", "getcurrentimage", "roimanager",
                 "#@ imageplus", "#@imageplus")
# ...and these mean it walks every open window, so every open image is captured.
_ENUMERATES = ("getidlist", "getimagetitles", "getimagecount")

# Prompts this module cannot answer. A script that uses one stays a person's job.
_UNSUPPORTED_PROMPTS = (
    (re.compile(r"\b(?:javax\.swing\.)?JOptionPane\s*\."), "a JOptionPane prompt"),
    (re.compile(r"\bnew\s+(?:javax\.swing\.)?JDialog\s*\("), "a Swing JDialog"),
    (re.compile(r"\bnew\s+(?:java\.awt\.)?(?:Dialog|FileDialog)\s*\("), "an AWT dialog"),
    (re.compile(r"\bnew\s+(?:ij\.io\.)?(?:OpenDialog|SaveDialog|DirectoryChooser)\s*\("),
     "a file or folder chooser"),
    (re.compile(r"^\s*#@(?!\s*(?:ImageJ|Context|\w+Service|ImagePlus|Dataset)\b)", re.M),
     "a #@ script parameter (asked in its own input window)"),
)

# Dialog windows (identityHashCode) a Playback is answering, so _WindowMonitor does
# not take them for a dialog nobody will answer.
_CLAIMED: set = set()
_CLAIMED_LOCK = threading.Lock()


# ── Pure helpers (no JVM) ────────────────────────────────────────────────────

def project_root_for(script_dir: str) -> Optional[str]:
    """<root> for a script saved under <root>/scripts/<kind>/, else None."""
    parent = os.path.dirname(os.path.abspath(script_dir))
    if os.path.basename(parent) != "scripts":
        return None
    return os.path.dirname(parent)


def record_dir_for(project_root: str, script_path: str) -> str:
    rel = os.path.relpath(os.path.abspath(script_path), os.path.abspath(project_root))
    return os.path.join(project_root, REPLAY_DIR, rel.replace(os.sep, "__"))


def script_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def reads_live_state(code: str) -> bool:
    lowered = code.lower()
    return any(marker in lowered for marker in _LIVE_MARKERS)


def unsupported_prompts(code: str) -> list:
    """Prompts in the script that a recording cannot answer."""
    return [label for pattern, label in _UNSUPPORTED_PROMPTS if pattern.search(code)]


def load_record(record_dir: str) -> Optional[dict]:
    """{meta, answers, state} of a saved record, or None when there is none."""
    try:
        with open(os.path.join(record_dir, META), encoding="utf-8") as handle:
            meta = json.load(handle)
        with open(os.path.join(record_dir, ANSWERS), encoding="utf-8") as handle:
            answers = json.load(handle)
        with open(os.path.join(record_dir, STATE), encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return None
    return {"meta": meta, "answers": answers, "state": state}


def describe(record: dict) -> list:
    """One plain line per reopened image and per answered dialog, for the user."""
    lines = []
    for image in record["state"].get("images", []):
        extras = [name for name, key in (("ROI", "roi"), ("threshold", "threshold"))
                  if image.get(key)]
        lines.append(f"reopens '{image['title']}' as it was"
                     + (f" (with its {' and '.join(extras)})" if extras else ""))
    if record["state"].get("roi_manager"):
        lines.append("restores the ROI Manager")
    for answer in record["answers"]:
        commands = _macro_commands(answer.get("macro", ""))
        if answer.get("state"):
            lines.append(f"puts Fiji back as you left it during '{answer['title']}': "
                         + _describe_snapshot(answer["state"]))
        elif commands:
            lines.append(f"repeats what you did in Fiji during '{answer['title']}': "
                         + "; ".join(_show(c) for c in commands[:6])
                         + (f" (+{len(commands) - 6} more)" if len(commands) > 6 else ""))
        values = [f"{label} = {_show(value)}" for label, value in answer.get("labelled", [])]
        button = answer.get("button", "ok")
        text = f"answers '{answer['title']}'"
        if values:
            text += ": " + ", ".join(values)
        if button != "ok":
            text += f" [{button}]"
        lines.append(text)
    return lines


def describe_handwork(record: dict) -> list:
    """What the person did in the recorded run, for a step whose result is reused
    instead of replayed."""
    lines = [f"you prepared '{image['title']}' by hand"
             for image in record["state"].get("images", [])]
    for answer in record["answers"]:
        if answer.get("kind") == "MessageDialog":
            continue
        values = [f"{label} = {_show(value)}" for label, value in answer.get("labelled", [])]
        commands = _macro_commands(answer.get("macro", ""))
        if answer.get("state"):
            lines.append(f"you worked in Fiji during '{answer['title']}' and left: "
                         + _describe_snapshot(answer["state"]))
        elif commands:
            lines.append(f"you worked in Fiji during '{answer['title']}': "
                         + "; ".join(_show(c) for c in commands[:6]))
        else:
            lines.append(f"you answered '{answer['title']}'"
                         + (": " + ", ".join(values) if values else ""))
    return lines


def _macro_commands(macro: str) -> list:
    return [line.strip() for line in (macro or "").splitlines()
            if line.strip() and not line.strip().startswith("//")]


def _show(value) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    text = str(value)
    return text if len(text) <= 60 else text[:57] + "..."


def is_claimed(window) -> bool:
    try:
        from jpype import JClass
        key = int(JClass("java.lang.System").identityHashCode(window))
    except Exception:
        return False
    with _CLAIMED_LOCK:
        return key in _CLAIMED


# ── Java side ────────────────────────────────────────────────────────────────

def _j(name: str):
    from jpype import JClass
    return JClass(name)


def _wid(window) -> int:
    return int(_j("java.lang.System").identityHashCode(window))


def _dialog_kind(window) -> Optional[str]:
    """The dialog types this module records and answers."""
    for kind, cls in (("GenericDialog", "ij.gui.GenericDialog"),
                      ("WaitForUserDialog", "ij.gui.WaitForUserDialog"),
                      ("YesNoCancelDialog", "ij.gui.YesNoCancelDialog"),
                      ("MessageDialog", "ij.gui.MessageDialog")):
        try:
            if isinstance(window, _j(cls)):
                return kind
        except Exception:
            continue
    return None


def _title(window) -> str:
    try:
        return str(window.getTitle() or "")
    except Exception:
        return ""


def _items(vector) -> list:
    return list(vector) if vector is not None else []


def _component_labels(container) -> dict:
    """identityHashCode(field) -> the text of the Label laid out just before it.

    GenericDialog has no getter for a field's label; it adds the Label and then the
    field, so walking the components in order pairs them up."""
    Label = _j("java.awt.Label")
    Container = _j("java.awt.Container")
    labels, last = {}, [""]

    def walk(parent):
        for comp in parent.getComponents():
            if isinstance(comp, Label):
                last[0] = str(comp.getText() or "").strip().rstrip(":")
            elif isinstance(comp, Container) and comp.getComponentCount() > 0:
                walk(comp)
            else:
                labels[_wid(comp)] = last[0]
    walk(container)
    return labels


def _generic_values(dialog) -> dict:
    groups = []
    for group in _items(dialog.getRadioButtonGroups()):
        selected = group.getSelectedCheckbox()
        groups.append(str(selected.getLabel()) if selected is not None else None)
    return {
        "numeric": [str(f.getText()) for f in _items(dialog.getNumericFields())],
        "string": [str(f.getText()) for f in _items(dialog.getStringFields())],
        "checkbox": [bool(c.getState()) for c in _items(dialog.getCheckboxes())],
        "choice": [str(c.getSelectedItem()) for c in _items(dialog.getChoices())],
        "radio": groups,
        "textarea": [str(a.getText()) for a in (dialog.getTextArea1(), dialog.getTextArea2())
                     if a is not None],
    }


def _generic_labelled(dialog, values: dict) -> list:
    """(label, value) pairs in the dialog's own order, for describe()."""
    labels = _component_labels(dialog)
    out = []
    for key, getter in (("choice", dialog.getChoices), ("numeric", dialog.getNumericFields),
                        ("string", dialog.getStringFields)):
        for field, value in zip(_items(getter()), values[key]):
            out.append([labels.get(_wid(field)) or key, value])
    for box, value in zip(_items(dialog.getCheckboxes()), values["checkbox"]):
        out.append([str(box.getLabel() or "checkbox"), value])
    for index, (group, value) in enumerate(zip(_items(dialog.getRadioButtonGroups()),
                                               values["radio"])):
        chosen = group.getSelectedCheckbox()
        out.append([(labels.get(_wid(chosen)) if chosen is not None else "")
                    or f"option {index + 1}", value])
    return out


def _private(window, cls: str, field: str):
    declared = _j(cls).class_.getDeclaredField(field)
    declared.setAccessible(True)
    return declared.get(window)


def _read_answer(window, kind: str) -> dict:
    answer = {"kind": kind, "title": _title(window)}
    if kind == "GenericDialog":
        values = _generic_values(window)
        answer["values"] = values
        answer["labelled"] = _generic_labelled(window, values)
        answer["button"] = ("ok" if window.wasOKed() else
                            "cancel" if window.wasCanceled() else "no")
    elif kind == "WaitForUserDialog":
        answer["button"] = "cancel" if window.escPressed() else "ok"
    elif kind == "YesNoCancelDialog":
        answer["button"] = ("yes" if window.yesPressed() else
                            "cancel" if window.cancelPressed() else "no")
    else:
        answer["button"] = "ok"
    return answer


# ── Fiji as the user left it when a pause ended ──────────────────────────────
#
# Replaying the user's actions cannot be complete (Fiji's Recorder writes nothing for
# freehand or brush selections, pencil strokes, moved ROIs ...). What the script reads
# after the pause is the STATE they left, so that is what is kept and put back.

def _lets_user_work(window, kind: str) -> bool:
    if kind == "WaitForUserDialog":
        return True
    try:
        return isinstance(window, _j("ij.gui.NonBlockingGenericDialog"))
    except Exception:
        return False


def _open_images() -> list:
    """[((title, nth window with that title), ImagePlus)] in window order."""
    WindowManager = _j("ij.WindowManager")
    seen, images = {}, []
    for image_id in (WindowManager.getIDList() or []):
        imp = WindowManager.getImage(image_id)
        if imp is None:
            continue
        title = str(imp.getTitle())
        seen[title] = seen.get(title, -1) + 1
        images.append(((title, seen[title]), imp))
    return images


def _pixel_hash(imp):
    stack = imp.getStack()
    if stack.isVirtual():
        # shortcut: edits to a virtual stack are not detected, hash slices on demand
        # if hand-edited virtual stacks ever need replaying
        return None
    Arrays = _j("java.util.Arrays")
    return ([int(imp.getType()), int(imp.getWidth()), int(imp.getHeight()),
             int(imp.getNChannels()), int(imp.getNSlices()), int(imp.getNFrames())]
            + [int(Arrays.hashCode(stack.getPixels(i)))
               for i in range(1, int(stack.getSize()) + 1)])


def _save_tiff_copy(imp, path: str) -> None:
    # FileSaver renames the window after what it saved and marks it saved; undo that
    title, original, changes = imp.getTitle(), imp.getOriginalFileInfo(), imp.changes
    saver = _j("ij.io.FileSaver")(imp)
    saved = saver.saveAsTiffStack(path) if imp.getStackSize() > 1 else saver.saveAsTiff(path)
    imp.setTitle(title)
    imp.setFileInfo(original)
    imp.changes = changes
    if not saved:
        raise RuntimeError(f"could not save a copy of '{title}'")


def _save_manager(manager, path: str) -> list:
    """Every entry, in list order, and which ones were selected. Not the manager's
    own Save: that writes only the selected entries, a lone entry as a bare .roi,
    and a line into Fiji's Recorder."""
    RoiEncoder = _j("ij.io.RoiEncoder")
    with zipfile.ZipFile(path, "w") as archive:
        for index, roi in enumerate(manager.getRoisAsArray()):
            archive.writestr(f"{index:05d}.roi", bytes(RoiEncoder.saveAsByteArray(roi)))
    return [int(i) for i in manager.getSelectedIndexes()]


def _load_manager(manager, saved: str, selected=None) -> None:
    manager.reset()
    RoiDecoder = _j("ij.io.RoiDecoder")
    if not zipfile.is_zipfile(saved):
        # a record made with the manager's own Save and one entry: a bare .roi
        manager.addRoi(RoiDecoder.open(saved))
        return
    with zipfile.ZipFile(saved) as archive:
        for name in sorted(archive.namelist()):
            if name.lower().endswith(".roi"):
                manager.addRoi(RoiDecoder.openFromByteArray(archive.read(name)))
    if selected:
        manager.setSelectedIndexes(selected)


def _snapshot(folder: str, prefix: str, baseline: dict) -> dict:
    """Everything a script can read back after a pause. `baseline` maps the images
    open when the pause began to their pixel hash; pixels are saved only for images
    that are new or changed since then."""
    WindowManager = _j("ij.WindowManager")
    RoiEncoder = _j("ij.io.RoiEncoder")
    NO_THRESHOLD = float(_j("ij.process.ImageProcessor").NO_THRESHOLD)
    RGB = _j("ij.ImagePlus").COLOR_RGB
    current = WindowManager.getCurrentImage()
    state = {"images": [], "active": None, "roi_manager": None, "results": None}
    for number, (key, imp) in enumerate(_open_images()):
        entry = {"title": key[0], "nth": key[1],
                 "position": [int(imp.getChannel()), int(imp.getSlice()), int(imp.getFrame())],
                 "roi": None, "overlay": [], "threshold": None, "display": None}
        pixels = _pixel_hash(imp)
        if key not in baseline or (pixels is not None and pixels != baseline[key]):
            entry["file"] = f"{prefix}_img{number}.tif"
            _save_tiff_copy(imp, os.path.join(folder, entry["file"]))
        roi = imp.getRoi()
        if roi is not None:
            name = f"{prefix}_img{number}.roi"
            if RoiEncoder.save(roi, os.path.join(folder, name)):
                entry["roi"] = name
        overlay = imp.getOverlay()
        for index in range(int(overlay.size()) if overlay is not None else 0):
            name = f"{prefix}_img{number}_overlay{index}.roi"
            if RoiEncoder.save(overlay.get(index), os.path.join(folder, name)):
                entry["overlay"].append(name)
        low = float(imp.getProcessor().getMinThreshold())
        if low != NO_THRESHOLD:
            entry["threshold"] = [low, float(imp.getProcessor().getMaxThreshold())]
        if imp.getType() != RGB:
            if imp.isComposite():
                entry["display"] = [[float(lut.min), float(lut.max)] for lut in imp.getLuts()]
                entry["display_mode"] = int(imp.getDisplayMode())
            else:
                entry["display"] = [[float(imp.getDisplayRangeMin()),
                                     float(imp.getDisplayRangeMax())]]
        if current is not None and imp.getID() == current.getID():
            state["active"] = [key[0], key[1]]
        state["images"].append(entry)
    manager = _j("ij.plugin.frame.RoiManager").getInstance()
    if manager is not None:
        state["roi_manager"] = ""                       # open but empty
        if manager.getCount() > 0:
            state["roi_manager"] = f"{prefix}_RoiSet.zip"
            state["roi_manager_selected"] = _save_manager(
                manager, os.path.join(folder, state["roi_manager"]))
    table = _j("ij.measure.ResultsTable").getResultsTable()
    if table is not None and table.size() > 0:
        # as numbers, not through a CSV: saving a table rounds to its display precision
        # shortcut: one Java call per cell, export per column if tables get huge
        columns = [str(h) for h in table.getHeadings() if str(h) not in ("", " ", "Label")]
        rows = []
        for row in range(int(table.size())):
            cells = []
            for column in columns:
                value = float(table.getValue(column, row))
                cells.append(str(table.getStringValue(column, row)) if value != value else value)
            label = table.getLabel(row)
            rows.append([None if label is None else str(label), cells])
        state["results"] = f"{prefix}_results.json"
        with open(os.path.join(folder, state["results"]), "w", encoding="utf-8") as handle:
            json.dump({"columns": columns, "rows": rows}, handle)
    return state


def _open_roi(path: str):
    """RoiDecoder names a nameless ROI after its file; the user's selection had no name."""
    roi = _j("ij.io.RoiDecoder").open(path)
    if roi is not None and str(roi.getName()) == os.path.splitext(os.path.basename(path))[0]:
        roi.setName(None)
    return roi


def _apply_snapshot(folder: str, state: dict) -> Optional[str]:
    """Put Fiji back as recorded. Returns a reason when that is not possible."""
    IJ = _j("ij.IJ")
    WindowManager = _j("ij.WindowManager")
    RoiDecoder = _j("ij.io.RoiDecoder")
    NO_LUT_UPDATE = _j("ij.process.ImageProcessor").NO_LUT_UPDATE
    now = dict(_open_images())
    wanted = {(e["title"], e["nth"]) for e in state["images"]}
    for key, imp in now.items():
        if key not in wanted:                 # the user closed it during the pause
            imp.changes = False
            imp.close()
    for entry in state["images"]:
        key = (entry["title"], entry["nth"])
        imp = now.get(key)
        saved = (IJ.openImage(os.path.join(folder, entry["file"]))
                 if entry.get("file") else None)
        if imp is None:
            if saved is None:
                return f"image '{entry['title']}' of the recorded run is not open"
            imp = saved                       # an image the user made during the pause
            imp.setTitle(entry["title"])
            imp.show()
        elif saved is not None:               # pixels the user changed
            imp.setStack(saved.getStack(), saved.getNChannels(), saved.getNSlices(),
                         saved.getNFrames())
            imp.setCalibration(saved.getCalibration())
        if entry.get("display"):
            if len(entry["display"]) > 1:
                imp.setDisplayMode(entry.get("display_mode", imp.getDisplayMode()))
                for channel, (low, high) in enumerate(entry["display"], start=1):
                    imp.setC(channel)
                    imp.setDisplayRange(low, high)
            else:
                imp.setDisplayRange(*entry["display"][0])
        imp.setPosition(*entry["position"])
        if entry.get("threshold"):
            imp.getProcessor().setThreshold(entry["threshold"][0], entry["threshold"][1],
                                            NO_LUT_UPDATE)
        else:
            imp.getProcessor().resetThreshold()
        overlay = None
        if entry.get("overlay"):
            overlay = _j("ij.gui.Overlay")()
            for name in entry["overlay"]:
                overlay.add(_open_roi(os.path.join(folder, name)))
        imp.setOverlay(overlay)
        if entry.get("roi"):
            imp.setRoi(_open_roi(os.path.join(folder, entry["roi"])))
        else:
            imp.deleteRoi()
        imp.updateAndDraw()
    RoiManager = _j("ij.plugin.frame.RoiManager")
    if state.get("roi_manager"):
        _load_manager(RoiManager.getRoiManager(), os.path.join(folder, state["roi_manager"]),
                      state.get("roi_manager_selected"))
    elif RoiManager.getInstance() is not None:
        RoiManager.getInstance().reset()
    table = _j("ij.measure.ResultsTable").getResultsTable()
    if state.get("results"):
        with open(os.path.join(folder, state["results"]), encoding="utf-8") as handle:
            saved_table = json.load(handle)
        table.reset()
        for label, cells in saved_table["rows"]:
            table.incrementCounter()
            if label is not None:
                table.addLabel(label)
            for column, value in zip(saved_table["columns"], cells):
                table.addValue(column, value)
        table.show("Results")
    elif table is not None and table.size() > 0:
        table.reset()
    if state.get("active"):
        active = dict(_open_images()).get(tuple(state["active"]))
        if active is not None and active.getWindow() is not None:
            WindowManager.setCurrentWindow(active.getWindow())
    return None


def _describe_snapshot(state: dict) -> str:
    parts = []
    for entry in state["images"]:
        bits = [name for name, key in (("edited pixels", "file"), ("selection", "roi"),
                                       ("overlay", "overlay"), ("threshold", "threshold"))
                if entry.get(key)]
        if bits:
            parts.append(f"'{entry['title']}' with its {', '.join(bits)}")
    if state.get("roi_manager"):
        parts.append("the ROI Manager")
    if state.get("results"):
        parts.append("the Results table")
    return "; ".join(parts) or "the open images"


class _Watcher:
    """Polls the AWT window list on its own thread, like _WindowMonitor does."""

    def __init__(self, interval: float):
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._before = set()

    def start(self):
        Window = _j("java.awt.Window")
        self._before = {_wid(w) for w in Window.getWindows() if w.isVisible()}
        self._thread.start()
        return self

    def _run(self):
        while not self._stop.is_set():
            try:
                self.poll()
            except Exception:
                pass
            time.sleep(self._interval)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2.0)
        try:
            self.poll()          # a dialog closed in the last interval
        except Exception:
            pass

    def poll(self):
        raise NotImplementedError


# ── Recording ────────────────────────────────────────────────────────────────

class Recording(_Watcher):
    """Started by run_groovy_script before the script, finished after it."""

    def __init__(self, record_dir: str, code: str):
        super().__init__(interval=0.03)
        self._final = record_dir
        # Own folder per run: the agent can start the script again while an earlier run
        # still waits on its pause, and the two must not write into each other's record.
        self._token = f"{os.getpid()}.{time.time_ns()}"
        self._pending = f"{record_dir}.pending.{self._token}"
        self._latest = record_dir + ".latest"    # names the run started last
        self._code = code
        self._open: dict = {}        # wid -> (order, window, kind)
        self._answers: dict = {}     # order -> answer
        self._order = 0
        self._state = {"images": [], "roi_manager": None}
        self._recorder = None        # Fiji's Recorder, hidden, when we started it
        self._recorder_flag = None   # Recorder.record as it was before the run
        self._text_at_open: dict = {}
        self._baseline: dict = {}    # order -> {image key: pixel hash} when a pause opened
        self._snaps: dict = {}       # order -> Fiji's state when the user ended the pause
        self._hook = None
        self.note = ""

    def start(self):
        os.makedirs(self._pending, exist_ok=True)
        with open(self._latest, "w", encoding="utf-8") as handle:
            handle.write(self._token)
        if reads_live_state(self._code):
            try:
                self._capture_state()
            except Exception as exc:     # never fail the user's run over a record
                self.note = f"open images were not captured ({exc})"
        self._start_recorder()
        self._start_hook()
        return super().start()

    # -- the moment the user ends a pause --------------------------------------
    #
    # The poll notices a closed dialog up to an interval late, when the script may
    # already have changed the images. An AWT event listener sees the click or key
    # BEFORE the dialog does, so the state is saved while the script still waits.

    def _start_hook(self) -> None:
        try:
            from jpype import JProxy
            self._hook = JProxy("java.awt.event.AWTEventListener",
                                dict={"eventDispatched": self._on_event})
            AWTEvent = _j("java.awt.AWTEvent")
            _j("java.awt.Toolkit").getDefaultToolkit().addAWTEventListener(
                self._hook, AWTEvent.MOUSE_EVENT_MASK | AWTEvent.KEY_EVENT_MASK
                | AWTEvent.WINDOW_EVENT_MASK)
        except Exception as exc:
            self._hook = None
            self.note = (self.note + "; " if self.note else "") + f"no pause hook ({exc})"

    def _stop_hook(self) -> None:
        if self._hook is not None:
            try:
                _j("java.awt.Toolkit").getDefaultToolkit().removeAWTEventListener(self._hook)
            except Exception:
                pass

    def _on_event(self, event) -> None:
        try:
            kind = int(event.getID())
            if kind == 401:                                   # KEY_PRESSED
                if int(event.getKeyCode()) not in (10, 27):   # Enter, Escape
                    return
            elif kind not in (501, 201):                      # MOUSE_PRESSED, WINDOW_CLOSING
                return
            source = event.getSource()
            Window = _j("java.awt.Window")
            window = (source if isinstance(source, Window)
                      else _j("javax.swing.SwingUtilities").getWindowAncestor(source))
            entry = self._open.get(_wid(window)) if window is not None else None
            if entry and entry[0] not in self._answers and _lets_user_work(window, entry[2]):
                self._take_snapshot(entry[0])
        except Exception as exc:          # never break the user's click over a record
            self.note = (self.note + "; " if self.note else "") + f"pause state not saved ({exc})"

    def _take_snapshot(self, order: int) -> None:
        self._snaps[order] = _snapshot(self._pending, f"pause_{order}",
                                       self._baseline.get(order, {}))

    # -- Fiji's Recorder: what the user does by hand while a script waits -------

    def _start_recorder(self) -> None:
        try:
            Recorder = _j("ij.plugin.frame.Recorder")
            self._recorder_flag = bool(Recorder.record)
            if Recorder.getInstance() is None:      # the user's own Recorder is reused
                self._recorder = Recorder(False)    # hidden window
            # JPype cannot assign a static field directly
            Recorder.class_.getField("record").setBoolean(None, True)
        except Exception as exc:
            self.note = (self.note + "; " if self.note else "") + f"Recorder unavailable ({exc})"

    def _recorder_text(self) -> str:
        try:
            instance = _j("ij.plugin.frame.Recorder").getInstance()
            return str(instance.getText()) if instance is not None else ""
        except Exception:
            return ""

    def _stop_recorder(self) -> None:
        try:
            Recorder = _j("ij.plugin.frame.Recorder")
            if self._recorder is not None:
                self._recorder.close()
            if self._recorder_flag is not None:
                Recorder.class_.getField("record").setBoolean(None, self._recorder_flag)
        except Exception:
            pass

    def poll(self):
        Window = _j("java.awt.Window")
        for window in Window.getWindows():
            wid = _wid(window)
            if wid in self._open or wid in self._before or not window.isVisible():
                continue
            kind = _dialog_kind(window)
            if kind:
                self._open[wid] = (self._order, window, kind)
                self._text_at_open[self._order] = len(self._recorder_text())
                if _lets_user_work(window, kind):
                    self._baseline[self._order] = {key: _pixel_hash(imp)
                                                   for key, imp in _open_images()}
                self._order += 1
        for wid, (order, window, kind) in list(self._open.items()):
            if order not in self._answers and not window.isVisible():
                answer = _read_answer(window, kind)
                if _lets_user_work(window, kind):
                    try:
                        if order not in self._snaps:
                            # closed without a click or key we saw: late, but better
                            # than nothing
                            self._take_snapshot(order)
                        answer["state"] = self._snaps[order]
                    except Exception as exc:   # the poll retries forever on a raise
                        self.note = ((self.note + "; " if self.note else "")
                                     + f"pause state not saved ({exc})")
                # Recorder lines written while this dialog was open are the user's own
                # work in Fiji before answering it (e.g. drawing the ROI a pause asks for)
                macro = self._recorder_text()[self._text_at_open.get(order, 0):]
                if _macro_commands(macro):
                    answer["macro"] = macro
                self._answers[order] = answer

    def finish(self, succeeded: bool) -> None:
        self.stop()
        self._stop_hook()
        self._stop_recorder()
        try:
            with open(self._latest, encoding="utf-8") as handle:
                superseded = handle.read() != self._token
        except OSError:
            superseded = False
        if not succeeded or superseded:
            # A run the agent has since replaced must not overwrite the newer record.
            shutil.rmtree(self._pending, ignore_errors=True)
            if superseded:
                self.note = ((self.note + "; " if self.note else "")
                             + "not kept: the script was started again before this run ended")
            return
        # Written even when empty: "it ran and nothing had to be answered" (a script whose
        # only prompt is an IJ.error on a failure branch) is what lets export accept it.
        answers = [self._answers[k] for k in sorted(self._answers)]
        shutil.rmtree(self._final, ignore_errors=True)
        for name, data in ((ANSWERS, answers), (STATE, self._state),
                           (META, {"script_sha256": script_hash(self._code),
                                   "recorded": time.strftime("%Y-%m-%dT%H:%M:%S")})):
            with open(os.path.join(self._pending, name), "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
        os.replace(self._pending, self._final)

    def _capture_state(self) -> None:
        WindowManager = _j("ij.WindowManager")
        current = WindowManager.getCurrentImage()
        lowered = self._code.lower()
        everything = any(m in lowered for m in _ENUMERATES)
        images = [WindowManager.getImage(i) for i in (WindowManager.getIDList() or [])]
        for number, imp in enumerate(i for i in images if i is not None):
            title = str(imp.getTitle())
            is_current = current is not None and imp.getID() == current.getID()
            if not (everything or is_current
                    or f'"{title}"' in self._code or f"'{title}'" in self._code):
                continue
            self._state["images"].append(self._capture_image(imp, number, is_current))
        RoiManager = _j("ij.plugin.frame.RoiManager")
        manager = RoiManager.getInstance()
        if manager is not None and manager.getCount() > 0:
            _save_manager(manager, os.path.join(self._pending, "RoiSet.zip"))
            self._state["roi_manager"] = "RoiSet.zip"
        # the image the script found active is reopened last, so it is active again
        self._state["images"].sort(key=lambda entry: entry["active"])

    def _capture_image(self, imp, number: int, is_current: bool) -> dict:
        entry = {"title": str(imp.getTitle()), "active": bool(is_current),
                 "position": [int(imp.getChannel()), int(imp.getSlice()), int(imp.getFrame())]}
        info = imp.getOriginalFileInfo()
        source = ""
        if info is not None and info.directory and info.fileName:
            source = os.path.join(str(info.directory), str(info.fileName))
        if source and os.path.isfile(source) and not imp.changes:
            entry["path"] = source               # unchanged on disk: reopen the original
        else:
            # FileSaver renames the window after what it saved and marks it saved; put
            # the user's window back exactly as it was.
            name = f"image_{number}.tif"
            title, original, changes = imp.getTitle(), imp.getOriginalFileInfo(), imp.changes
            saved = _j("ij.io.FileSaver")(imp).saveAsTiff(os.path.join(self._pending, name))
            imp.setTitle(title)
            imp.setFileInfo(original)
            imp.changes = changes
            if not saved:
                raise RuntimeError(f"could not save a copy of '{title}'")
            entry["file"] = name
        roi = imp.getRoi()
        if roi is not None:
            name = f"image_{number}.roi"
            if _j("ij.io.RoiEncoder").save(roi, os.path.join(self._pending, name)):
                entry["roi"] = name
        processor = imp.getProcessor()
        low = float(processor.getMinThreshold())
        if low != float(_j("ij.process.ImageProcessor").NO_THRESHOLD):
            entry["threshold"] = [low, float(processor.getMaxThreshold())]
        if imp.getType() != _j("ij.ImagePlus").COLOR_RGB:
            entry["display_range"] = [float(imp.getDisplayRangeMin()),
                                      float(imp.getDisplayRangeMax())]
        return entry


# ── Playback ─────────────────────────────────────────────────────────────────

class Playback(_Watcher):
    """Started by run_groovy_script in the pipeline's Fiji, before the script runs."""

    def __init__(self, record_dir: str, subs: Optional[dict] = None):
        super().__init__(interval=0.02)
        record = load_record(record_dir)
        if record is None:
            raise RuntimeError(f"no recorded run in {record_dir}")
        self._dir = record_dir
        self._answers = record["answers"]
        self._state = record["state"]
        self._subs = subs or {}
        self._next = 0
        self._handled: set = set()
        self.problem: Optional[str] = None

    def start(self):
        self._restore_state()
        return super().start()

    def finish(self) -> str:
        self.stop()
        with _CLAIMED_LOCK:
            _CLAIMED.difference_update(self._handled)
        left = [a for a in self._answers[self._next:] if a["kind"] != "MessageDialog"]
        if self.problem:
            return f"REPLAY PROBLEM: {self.problem}"
        if left:
            return (f"REPLAY NOTE: {len(left)} recorded dialog(s) never appeared, starting "
                    f"with '{left[0]['title']}'")
        return ""

    # -- images ---------------------------------------------------------------

    def _restore_state(self) -> None:
        IJ, WindowManager = _j("ij.IJ"), _j("ij.WindowManager")
        for entry in self._state.get("images", []):
            path = entry.get("path") or os.path.join(self._dir, entry["file"])
            imp = self._open(path)
            if imp is None:
                raise RuntimeError(f"could not reopen '{entry['title']}' from {path}")
            imp.setTitle(entry["title"])
            imp.show()
            deadline = time.monotonic() + 10
            while imp.getWindow() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            channel, z, frame = entry.get("position", [1, 1, 1])
            imp.setPosition(channel, z, frame)
            if entry.get("display_range"):
                imp.setDisplayRange(*entry["display_range"])
            if entry.get("threshold"):
                imp.getProcessor().setThreshold(
                    entry["threshold"][0], entry["threshold"][1],
                    _j("ij.process.ImageProcessor").NO_LUT_UPDATE)
            if entry.get("roi"):
                imp.setRoi(_open_roi(os.path.join(self._dir, entry["roi"])))
            if entry.get("active"):
                WindowManager.setCurrentWindow(imp.getWindow())
            print(f"[replay] reopened '{entry['title']}'", flush=True)
        if self._state.get("roi_manager"):
            _load_manager(_j("ij.plugin.frame.RoiManager").getRoiManager(),
                          os.path.join(self._dir, self._state["roi_manager"]))
            print("[replay] restored the ROI Manager", flush=True)
        IJ.wait(200)       # let the windows settle before the script looks for them

    @staticmethod
    def _open(path: str):
        from imagentj.imagej_context import needs_bioformats, open_image_windowless
        if needs_bioformats(path):
            images = open_image_windowless(path) or []
            return images[0] if images else None
        return _j("ij.IJ").openImage(path)

    # -- dialogs --------------------------------------------------------------

    def poll(self):
        Window = _j("java.awt.Window")
        for window in Window.getWindows():
            wid = _wid(window)
            if wid in self._handled or wid in self._before or not window.isVisible():
                continue
            kind = _dialog_kind(window)
            if kind is None:
                continue
            self._handled.add(wid)
            expected = self._expected_for(kind)
            reason = self._mismatch(window, kind, expected)
            if reason:
                # Leave it open: the unattended monitor stops the step and reports it.
                if not self.problem:
                    self.problem = reason
                print(f"[replay] {reason}", flush=True)
                continue
            with _CLAIMED_LOCK:
                _CLAIMED.add(wid)
            if expected.get("state"):
                reason = _apply_snapshot(self._dir, expected["state"])
                if reason:
                    # leave the dialog open: the unattended monitor stops the step
                    self.problem = self.problem or reason
                    print(f"[replay] {reason}", flush=True)
                    continue
                print(f"[replay] put Fiji back as you left it during '{expected['title']}'",
                      flush=True)
            elif _macro_commands(expected.get("macro", "")):
                # the user's own Fiji work during this pause, as the Recorder wrote it
                print(f"[replay] repeating your Fiji steps during '{expected['title']}'",
                      flush=True)
                _j("ij.IJ").runMacro(self._rewrite(expected["macro"]))
            self._answer(window, kind, expected)
            self._next += 1
            print(f"[replay] answered '{expected['title']}'", flush=True)

    def _expected_for(self, kind: str) -> Optional[dict]:
        # IJ.error goes to the Log in unattended runs, so a recorded message box may
        # never come back; it carries no answer, so step over it.
        while (self._next < len(self._answers) and kind != "MessageDialog"
               and self._answers[self._next]["kind"] == "MessageDialog"):
            self._next += 1
        return self._answers[self._next] if self._next < len(self._answers) else None

    def _mismatch(self, window, kind: str, expected: Optional[dict]) -> Optional[str]:
        title = _title(window)
        if expected is None:
            return f"dialog '{title}' is not in the recorded run"
        if expected["kind"] != kind or expected["title"] != title:
            return (f"dialog '{title}' appeared where the recorded run had "
                    f"'{expected['title']}'")
        if kind == "GenericDialog":
            now = _generic_values(window)
            for key, values in expected["values"].items():
                if len(now.get(key, [])) != len(values):
                    return f"dialog '{title}' has different fields than in the recorded run"
        return None

    def _answer(self, window, kind: str, expected: dict) -> None:
        if kind == "GenericDialog":
            self._fill(window, expected["values"])
            buttons = {"ok": 0, "cancel": 1, "no": 2}
            target = window.getButtons()[buttons.get(expected["button"], 0)]
        elif kind == "WaitForUserDialog":
            target = window.getButton()
        elif kind == "YesNoCancelDialog":
            field = {"yes": "yesB", "no": "noB", "cancel": "cancelB"}[expected["button"]]
            target = _private(window, "ij.gui.YesNoCancelDialog", field)
        else:
            target = next((c for c in _buttons(window)), None)
        if target is None:
            raise RuntimeError(f"no button to press in '{expected['title']}'")
        # Posted to the AWT event queue, so the click reaches the dialog's own
        # listener on the event thread exactly as a real one would.
        ActionEvent = _j("java.awt.event.ActionEvent")
        _j("java.awt.Toolkit").getDefaultToolkit().getSystemEventQueue().postEvent(
            ActionEvent(target, ActionEvent.ACTION_PERFORMED, str(target.getLabel())))

    def _fill(self, dialog, values: dict) -> None:
        sub = self._rewrite
        for field, text in zip(_items(dialog.getNumericFields()), values["numeric"]):
            field.setText(text)
        for field, text in zip(_items(dialog.getStringFields()), values["string"]):
            field.setText(sub(text))
        for box, state in zip(_items(dialog.getCheckboxes()), values["checkbox"]):
            box.setState(bool(state))
        for choice, item in zip(_items(dialog.getChoices()), values["choice"]):
            choice.select(item)
            if str(choice.getSelectedItem()) != item:
                raise RuntimeError(f"'{item}' is no longer offered in '{_title(dialog)}'")
        Checkbox = _j("java.awt.Checkbox")
        boxes = [c for c in _all_components(dialog) if isinstance(c, Checkbox)]
        for group, label in zip(_items(dialog.getRadioButtonGroups()), values["radio"]):
            match = next((c for c in boxes if c.getCheckboxGroup() == group
                          and str(c.getLabel()) == label), None)
            if match is not None:
                group.setSelectedCheckbox(match)
        areas = [a for a in (dialog.getTextArea1(), dialog.getTextArea2()) if a is not None]
        for area, text in zip(areas, values["textarea"]):
            area.setText(sub(text))

    def _rewrite(self, text: str) -> str:
        """A typed path that points into the project follows the run's output folder."""
        if not self._subs:
            return text
        from imagentj.pipeline_runner import rewrite
        return rewrite(text, self._subs)


def _all_components(container) -> list:
    Container = _j("java.awt.Container")
    out = []
    for comp in container.getComponents():
        out.append(comp)
        if isinstance(comp, Container):
            out.extend(_all_components(comp))
    return out


def _buttons(window) -> list:
    Button = _j("java.awt.Button")
    return [c for c in _all_components(window) if isinstance(c, Button)]
