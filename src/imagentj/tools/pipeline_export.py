"""export_pipeline: turn a finished project's final scripts into a one-click pipeline.

Writes <project>/pipeline.json + run_pipeline.sh, then proves the pipeline works
without the agent by replaying it into a scratch folder (see pipeline_runner.py).
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Optional

from langchain_core.tools import tool

from imagentj import detached
from imagentj.pipeline_runner import MANIFEST, PROGRESS, SRC_DIR
from .analyst_tools import (MAIN_ENV_IMPORTS, MAIN_ENV_STYLE, _DEFAULT_ENV,
                            _parse_env_header, _resolve_interpreter)
from .script_tools import _batch_env, _check_unattended_dialog_usage
from .state_ledger import _ledger_path, _load_ledger

_REPLAY_DIR = "pipeline_replay"
_MODES = ("auto", "frozen", "human")


def _interactive_reason(code: str, groovy: bool) -> Optional[str]:
    if groovy:
        hit = _check_unattended_dialog_usage(code)
        return hit.splitlines()[0] if hit else None
    return detached.interactive_reason(code) or detached.never_detach(code)


def _build_manifest(project_root: str, steps: list, input_root: Optional[str],
                    summary: str = "") -> tuple[dict, str]:
    """Validate the steps. Returns (manifest, error)."""
    root = os.path.abspath(project_root)
    ledger = _load_ledger(root)
    if input_root is None:
        paths = [e.get("path") if isinstance(e, dict) else e for e in ledger.get("input_files", [])]
        paths = [p for p in paths if p]
        input_root = os.path.commonpath(paths) if paths else ""
        if os.path.isfile(input_root):
            input_root = os.path.dirname(input_root)

    out_steps, problems, named = [], [], set()
    # input files a script names one by one, instead of listing the input folder
    # (a quoted literal, so file names with spaces or brackets are caught whole)
    named_re = (re.compile(r"""['"](""" + re.escape(input_root.rstrip("/")) + r"""/[^'"\n]+\.\w{2,5})['"]""")
                if input_root else None)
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
        if named_re:
            named |= {os.path.relpath(m, input_root) for m in named_re.findall(code)}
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
        reason = _interactive_reason(code, groovy)
        if reason and mode == "auto":
            problems.append(
                f"{label}: needs a person ({reason}). Set mode='human' if it must be redone "
                f"for every new dataset, or mode='frozen' if its result is reused (e.g. it "
                f"only produced a trained model), and list its outputs in `produces`.")
        if mode != "auto":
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
                          "mode": mode, "produces": produces})

    if not steps:
        problems.append("no steps given")
    manifest = {"version": 1, "summary": summary, "project_root": root, "input_root": input_root,
                "exported": time.strftime("%Y-%m-%dT%H:%M:%S"), "verified": False,
                "named_inputs": sorted(named),
                "steps": out_steps}
    return manifest, "\n".join(problems)


def _write(root: str, manifest: dict) -> None:
    with open(os.path.join(root, MANIFEST), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
    launcher = os.path.join(root, "run_pipeline.sh")
    with open(launcher, "w", encoding="utf-8") as handle:
        handle.write('#!/bin/bash\n# Re-runs this analysis without the agent. Options: '
                     '--input DIR --out DIR --unattended\n'
                     f'PYTHONPATH="{SRC_DIR}:$PYTHONPATH" exec "{sys.executable}" '
                     '-m imagentj.pipeline_runner "$(dirname "$(readlink -f "$0")")" "$@"\n')
    os.chmod(launcher, 0o755)


def _all_files(folder: str) -> set:
    return {os.path.relpath(os.path.join(d, f), folder)
            for d, _, files in os.walk(folder) for f in files}


def _limits(manifest: dict) -> list:
    if not manifest["named_inputs"]:
        return []
    return [f"NEW-DATA LIMIT — tell the user: the scripts name {len(manifest['named_inputs'])} "
            f"input files one by one, so the pipeline only runs on a folder with exactly "
            f"these file names. If the user wants to re-run on new or more images, have "
            f"the script list the input folder instead, then export again."]


def _replay(root: str, manifest: dict) -> str:
    """Run the pipeline into a scratch folder and compare with the project's own outputs."""
    replay = os.path.join(root, _REPLAY_DIR)
    shutil.rmtree(replay, ignore_errors=True)
    env = _batch_env()                               # batch-sized heap next to the app's JVM
    env["IMAGENTJ_BATCH_HEAP"] = env["IMAGENTJ_JVM_HEAP"]
    proc = subprocess.run(
        [sys.executable, "-m", "imagentj.pipeline_runner", root, "--out", replay, "--unattended"],
        env=env, capture_output=True, text=True, errors="replace")
    tail = "\n".join(l for l in proc.stdout.splitlines() if PROGRESS.match(l))
    if proc.returncode != 0:
        return (f"SUMMARY: ERROR — replay failed; the pipeline does NOT run on its own yet\n"
                f"STATUS: ERROR\n{tail}\n--- last output ---\n{proc.stdout[-2500:]}\n"
                f"Replay folder kept for inspection: {replay}\n"
                f"Usual causes: a step reads a file made by a script that is not in `steps`, "
                f"or steps are in the wrong order. Fix the step list and call export_pipeline again.")

    produced = {f for f in _all_files(replay) if not f.startswith("logs" + os.sep)}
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
    lines += _limits(manifest)
    if not_reproduced:
        lines.append(f"{len(not_reproduced)} existing project files were NOT regenerated. Fine "
                     f"for pilot/sweep leftovers; a FINAL deliverable in this list means a "
                     f"step is missing:\n  " + "\n  ".join(not_reproduced[:40]))
    if new:
        lines.append("Files the replay wrote that the project does not have:\n  "
                     + "\n  ".join(new[:20]))
    return "\n".join(lines)


@tool
def export_pipeline(project_root: str, steps: list[dict], input_root: Optional[str] = None,
                    verify: bool = True, summary: str = "") -> str:
    """Export the project's FINAL scripts as a pipeline the user can re-run with one click,
    with no agent involved. Call once the analysis is finished and documented.

    Args:
        project_root: Absolute project folder.
        steps: The scripts that make up the final analysis, IN RUN ORDER. Leave out failed
            attempts, single-image pilots, QC-only scripts and superseded versions. Each:
              script:   path of the .groovy/.py file (absolute or relative to the project)
              name:     optional short label
              does:     one plain sentence on what the step does; the user reads it
                        before starting a run
              mode:     "auto" (default) — runs every time.
                        "frozen" — never re-run; its result is reused on any data (model
                          training/fine-tuning incl. the annotation that fed it, a sweep
                          whose chosen values are already constants downstream).
                        "human" — a person must redo it for every NEW dataset (per-image
                          ROI drawing, manual correction, picking). Reused on the original data.
              produces: for frozen/human — files/folders the step left that later steps read.
              cwd:      only for a Python script that writes to RELATIVE paths — the
                        output_directory it was run with. Default: the project root.
            Approval gates are not steps; do not list them.
        input_root: Folder holding the raw input data. Default: derived from the ledger's
            input_files. It is what the user swaps to run the pipeline on new data.
        summary: One or two plain sentences on what the whole pipeline does and what
            result it gives; the user reads it before starting a run.
        verify: Keep True. Replays the pipeline into a scratch folder to prove it runs
            alone; it never touches or changes the existing results, so "do not re-analyse"
            or "do not change my results" is NOT a reason to skip it. Pass False only when
            the user explicitly says not to test-run the pipeline.
    """
    if not os.path.isfile(_ledger_path(project_root)):
        return (f"SUMMARY: ERROR — no state_ledger.json in {project_root}; pass the project's "
                f"own root folder\nSTATUS: ERROR")
    manifest, problems = _build_manifest(project_root, steps, input_root, summary)
    if problems:
        return f"SUMMARY: ERROR — pipeline not exported\nSTATUS: ERROR\n{problems}"
    root = manifest["project_root"]
    _write(root, manifest)
    if not verify:
        return (f"SUMMARY: SUCCESS — pipeline exported, NOT verified\nSTATUS: SUCCESS\n"
                f"Run it with: {os.path.join(root, 'run_pipeline.sh')}\n" + "\n".join(_limits(manifest)))
    return detached.run_or_detach(f"pipeline replay — {os.path.basename(root)}",
                                  lambda: _replay(root, manifest))
