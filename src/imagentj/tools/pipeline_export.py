"""export_pipeline: turn a finished project's final scripts into a one-click pipeline.

Writes <project>/pipeline.json + run_pipeline.sh, then proves the pipeline works
without the agent by replaying it into a scratch folder (see pipeline_runner.py).

A Groovy step the user answered dialogs in, or that worked on an image the user had
open, is exported with the record execute_script saved of that run (dialog_replay):
the pipeline answers the dialogs and reopens the images itself.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from typing import Optional

from langchain_core.tools import tool

from imagentj import detached, dialog_replay
from imagentj.pipeline_runner import INPUTS, MANIFEST, PROGRESS, SRC_DIR
from .analyst_tools import (MAIN_ENV_IMPORTS, MAIN_ENV_STYLE, _DEFAULT_ENV,
                            _parse_env_header, _resolve_interpreter)
from .script_tools import _batch_env, _check_unattended_dialog_usage
from .state_ledger import _ledger_path

_REPLAY_DIR = "pipeline_replay"
_MODES = ("auto", "frozen")


def _interactive_reason(code: str, groovy: bool) -> Optional[str]:
    if groovy:
        hit = _check_unattended_dialog_usage(code)
        return hit.splitlines()[0] if hit else None
    return detached.interactive_reason(code) or detached.never_detach(code)


def _human_input(root: str, full: str, code: str, groovy: bool, replay) -> bool:
    """A person's input belongs to this step, whether the run replays it or (a frozen
    step) only reuses what it left behind."""
    record = (dialog_replay.load_record(dialog_replay.record_dir_for(root, full))
              if groovy else None)
    if record:   # what happened decides: a dialog on a branch the run never took is nobody's input
        return bool(record["state"].get("images") or any(
            answer.get("kind") != "MessageDialog" for answer in record["answers"]))
    return bool(replay or _interactive_reason(code, groovy))


def _replay_record(root: str, full: str, code: str, label: str) -> tuple[Optional[str], list, str]:
    """(record folder relative to the project, its plain description, problem) for a
    Groovy step that needs a person: dialogs to answer, or an image the user had open."""
    reason = _interactive_reason(code, True)
    if not reason and not dialog_replay.reads_live_state(code):
        return None, [], ""
    needs = reason or "it works on an image that was open in Fiji"
    unsupported = dialog_replay.unsupported_prompts(code)
    if unsupported:
        return None, [], (f"{label}: needs a person ({', '.join(unsupported)}), which a pipeline "
                          f"cannot answer. Replace it with fixed values in the script, or set "
                          f"mode='frozen' and list its outputs in `produces`.")
    record_dir = dialog_replay.record_dir_for(root, full)
    record = dialog_replay.load_record(record_dir)
    if record is None:
        return None, [], (f"{label}: needs a person ({needs}) and no answered run of it was "
                          f"recorded. Run it once with execute_script — the user's dialog "
                          f"answers and open images are saved — then export again. Or set "
                          f"mode='frozen' and list its outputs in `produces`.")
    if record["meta"].get("script_sha256") != dialog_replay.script_hash(code):
        return None, [], (f"{label}: the script changed after its answered run was recorded. "
                          f"Run the final version once with execute_script, then export again.")
    return os.path.relpath(record_dir, root), dialog_replay.describe(record), ""


def _build_manifest(project_root: str, steps: list, summary: str = "") -> tuple[dict, str]:
    """Validate the steps. Returns (manifest, error)."""
    root = os.path.abspath(project_root)
    out_steps, problems, reused = [], [], []
    for index, step in enumerate(steps, 1):
        script = str(step.get("script", ""))
        full = script if os.path.isabs(script) else os.path.join(root, script)
        full = os.path.abspath(full)
        mode = step.get("mode", "auto")
        produces = [os.path.relpath(p, root) if os.path.isabs(p) else p
                    for p in step.get("produces", [])]
        label = f"step {index} ({os.path.basename(script)})"

        if not full.startswith(root + os.sep) or not os.path.isfile(full):
            problems.append(f"{label}: script not found inside the project: {full}")
            continue
        if not full.endswith((".py", ".groovy")):
            problems.append(f"{label}: only .py and .groovy scripts can be pipeline steps")
            continue
        if mode not in _MODES:
            problems.append(f"{label}: mode must be one of {_MODES}")
            continue
        with open(full, encoding="utf-8") as handle:
            code = handle.read()
        groovy = full.endswith(".groovy")
        interpreter, preamble = None, "import os\nimport sys"
        if not groovy:
            env = _parse_env_header(code)
            interpreter, error = _resolve_interpreter(env)
            if error:
                problems.append(f"{label}: {error}")
            if env == _DEFAULT_ENV:                  # what run_python_code pre-imports
                preamble = "\n".join(MAIN_ENV_IMPORTS + [preamble] + MAIN_ENV_STYLE)
        cwd = step.get("cwd") or ""
        cwd = os.path.relpath(cwd, root) if os.path.isabs(cwd) else cwd
        replay, replay_summary = None, []
        if mode == "auto" and groovy:
            replay, replay_summary, problem = _replay_record(root, full, code, label)
            if problem:
                problems.append(problem)
        elif mode == "auto":
            reason = _interactive_reason(code, groovy)
            if reason:
                problems.append(
                    f"{label}: needs a person ({reason}). Set mode='frozen' if its result is "
                    f"reused (e.g. it only produced a trained model or an annotation), and "
                    f"list its outputs in `produces`.")
        if mode != "auto" and produces and all(
                os.path.normpath(rel).split(os.sep)[0] == INPUTS for rel in produces):
            problems.append(f"{label}: lists only files in {INPUTS}/ — the project's input "
                            f"copies go into every run on their own, so no step is needed "
                            f"for them; leave it out")
            continue
        if mode != "auto":
            reused.append((label, os.path.relpath(full, root)))
            # reused, not replayed: still say what the person did in the original run
            record = (dialog_replay.load_record(dialog_replay.record_dir_for(root, full))
                      if groovy else None)
            if record:
                replay_summary = dialog_replay.describe_handwork(record)
            if not produces:
                problems.append(f"{label}: mode='{mode}' needs `produces` (the files/folders "
                                f"it left behind that later steps read)")
            for rel in produces:
                if not os.path.exists(os.path.join(root, rel)):
                    problems.append(f"{label}: `produces` entry does not exist: {rel}")
        out_steps.append({"name": step.get("name") or os.path.splitext(os.path.basename(full))[0],
                          "does": str(step.get("does") or ""),
                          "script": os.path.relpath(full, root), "interpreter": interpreter,
                          "preamble": "" if groovy else preamble, "cwd": cwd,
                          "mode": mode, "produces": produces,
                          # explicit flag: a person's input belongs to this step
                          "human_input": _human_input(root, full, code, groovy, replay),
                          "replay": replay,
                          "replay_summary": replay_summary})

    rerun = {step["script"] for step in out_steps if step["mode"] == "auto"}
    for label, script in reused:
        if script in rerun:
            problems.append(f"{label}: mode='frozen' names a script another step runs anyway. "
                            f"A frozen step is a script whose saved result is reused instead "
                            f"of running it; name the script that made its `produces`, or "
                            f"leave the step out")
    if not steps:
        problems.append("no steps given")
    manifest = {"version": 1, "summary": summary, "project_root": root,
                "exported": time.strftime("%Y-%m-%dT%H:%M:%S"), "verified": False,
                "steps": out_steps}
    return manifest, "\n".join(problems)


def _write(root: str, manifest: dict) -> None:
    with open(os.path.join(root, MANIFEST), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
    launcher = os.path.join(root, "run_pipeline.sh")
    with open(launcher, "w", encoding="utf-8") as handle:
        handle.write('#!/bin/bash\n# Re-runs this analysis on its original data without the '
                     'agent. Options: --out DIR | --in-place\n'
                     f'PYTHONPATH="{SRC_DIR}:$PYTHONPATH" exec "{sys.executable}" '
                     '-m imagentj.pipeline_runner "$(dirname "$(readlink -f "$0")")" "$@"\n')
    os.chmod(launcher, 0o755)


def _all_files(folder: str) -> set:
    return {os.path.relpath(os.path.join(d, f), folder)
            for d, _, files in os.walk(folder) for f in files}


def _replay(root: str, manifest: dict) -> str:
    """Run the pipeline into a scratch folder and compare with the project's own outputs."""
    replay = os.path.join(root, _REPLAY_DIR)
    shutil.rmtree(replay, ignore_errors=True)
    env = _batch_env()                               # batch-sized heap next to the app's JVM
    env["IMAGENTJ_BATCH_HEAP"] = env["IMAGENTJ_JVM_HEAP"]
    proc = subprocess.run(
        [sys.executable, "-m", "imagentj.pipeline_runner", root, "--out", replay],
        env=env, capture_output=True, text=True, errors="replace")
    tail = "\n".join(l for l in proc.stdout.splitlines() if PROGRESS.match(l))
    if proc.returncode != 0:
        return (f"SUMMARY: ERROR — replay failed; the pipeline does NOT run on its own yet\n"
                f"STATUS: ERROR\n{tail}\n--- last output ---\n{proc.stdout[-2500:]}\n"
                f"Replay folder kept for inspection: {replay}\n"
                f"Usual causes: a step reads a file made by a script that is not in `steps`, "
                f"or steps are in the wrong order. Fix the step list and call export_pipeline again.")

    produced = {f for f in _all_files(replay) if f.split(os.sep)[0] not in ("logs", INPUTS)}
    carried = set()                                  # copied in, not regenerated
    for step in manifest["steps"]:
        for rel in step["produces"] if step["mode"] != "auto" else []:
            full = os.path.join(root, rel)
            carried |= {rel} if os.path.isfile(full) else \
                {os.path.join(rel, f) for f in _all_files(full)}
    produced -= carried
    deliverables = {f for f in _all_files(root)
                    if f.split(os.sep)[0] in ("data", "figures", "processed_images")}
    not_reproduced = sorted(deliverables - produced - carried)
    new = sorted(produced - _all_files(root))
    if not produced:
        return ("SUMMARY: ERROR — replay ran but wrote nothing into the replay folder; the "
                "scripts probably build their output paths without the project root.\n"
                f"STATUS: ERROR\n{tail}")

    manifest["verified"] = True
    manifest["outputs"] = sorted(produced)           # shown to the user before a run
    _write(root, manifest)
    shutil.rmtree(replay, ignore_errors=True)        # only our own scratch copy
    lines = [f"SUMMARY: SUCCESS — pipeline replayed without the agent "
             f"({len(produced)} files regenerated)", "STATUS: SUCCESS", tail,
             f"Run it with: {os.path.join(root, 'run_pipeline.sh')}",
             "The scratch replay folder has been deleted again; the project's own results "
             "were not touched. Do not look for the replay files."]
    replayed = [step["name"] for step in manifest["steps"] if step.get("replay")]
    if replayed:
        lines.append("Tell the user which steps replay their own recorded answers and open "
                     "images (" + ", ".join(replayed) + "); they see the answers before a run.")
    if not_reproduced:
        lines.append(f"{len(not_reproduced)} existing project files were NOT regenerated. Fine "
                     f"for pilot/sweep leftovers; a FINAL deliverable in this list means a "
                     f"step is missing:\n  " + "\n  ".join(not_reproduced[:40]))
    if new:
        lines.append("Files the replay wrote that the project does not have:\n  "
                     + "\n  ".join(new[:20]))
    return "\n".join(lines)


@tool
def export_pipeline(project_root: str, steps: list[dict], verify: bool = True,
                    summary: str = "") -> str:
    """Export the project's FINAL scripts as a pipeline the user can re-run with one click
    on the original data, with no agent involved. Call once the analysis is finished and
    documented.

    Include EVERY script the final results depend on, from the first processing step on —
    also a segmentation the user steered through dialogs or ran on the image open in Fiji.
    Such a Groovy step stays "auto": when you ran it with execute_script, the user's dialog
    answers, what they did in Fiji during a pause, and the open images it read were
    recorded, and the pipeline replays them. If export says no run was recorded, run the
    final script once with execute_script and export again.

    Args:
        project_root: Absolute project folder.
        steps: The scripts that make up the final analysis, IN RUN ORDER. Leave out failed
            attempts, single-image pilots, QC-only scripts and superseded versions. Each:
              script:   path of the .groovy/.py file (absolute or relative to the project)
              name:     optional short label
              does:     one plain sentence on what the step does; the user reads it
                        before starting a run
              mode:     "auto" (default) — runs every time.
                        "frozen" — never re-run; its saved result is reused (model
                          training/fine-tuning incl. the annotation that fed it, napari
                          annotation or manual correction, a sweep whose chosen values are
                          already constants downstream).
              produces: for frozen — files/folders the step left that later steps read.
              cwd:      only for a Python script that writes to RELATIVE paths — the
                        output_directory it was run with. Default: the project root.
            Approval gates are not steps; do not list them. Neither is getting the
            input images into place: the project's raw_images/ goes into every run
            on its own.
        summary: One or two plain sentences on what the whole pipeline does and what
            result it gives; the user reads it before starting a run.
        verify: Keep True. Replays the pipeline into a scratch folder to prove it runs
            alone; it never touches or changes the existing results, so "do not re-analyse"
            or "do not change my results" is NOT a reason to skip it. Pass False only when
            the user explicitly says not to test-run the pipeline.
    """
    from imagentj.pipeline_status import busy_message
    waiting = busy_message("Exporting the pipeline")
    if waiting:
        return waiting
    # a full-pipeline project has a ledger; a quick-mode one only the workspace folders
    if not (os.path.isfile(_ledger_path(project_root))
            or os.path.isdir(os.path.join(project_root, "scripts"))):
        return (f"SUMMARY: ERROR — {project_root} is not a project folder (no state_ledger.json "
                f"or scripts/); pass the folder setup_analysis_workspace created\nSTATUS: ERROR")
    manifest, problems = _build_manifest(project_root, steps, summary)
    if problems:
        return f"SUMMARY: ERROR — pipeline not exported\nSTATUS: ERROR\n{problems}"
    root = manifest["project_root"]
    _write(root, manifest)
    if not verify:
        return (f"SUMMARY: SUCCESS — pipeline exported, NOT verified\nSTATUS: SUCCESS\n"
                f"Run it with: {os.path.join(root, 'run_pipeline.sh')}")
    return detached.run_or_detach(f"pipeline replay — {os.path.basename(root)}",
                                  lambda: _replay(root, manifest))
