"""
Replays a project's exported pipeline (pipeline.json) with no agent involved.

    python -m imagentj.pipeline_runner <project_dir> [--out DIR] [--in-place]

It always runs on the project's original data. Every run writes into its own folder,
<project>/pipeline_runs/<timestamp>/ (or --out), so earlier results are never
overwritten. --in-place is the explicit opt-in to overwrite the project's own results.

pipeline.json is written by the `export_pipeline` tool. Each step has a mode:

  auto    runs every time. A Groovy step the user answered dialogs in, or that
          worked on an image the user had open, carries a `replay` record
          (dialog_replay): the images are reopened as they were and every dialog
          is answered as the user answered it.
  frozen  never re-runs; its outputs are reused (a trained model, the annotation
          that fed it, a one-off parameter sweep). With --out they are copied to
          the new folder.

The project's input copies (raw_images/) are copied into every new run folder.

Nobody is at the keyboard during a run: a dialog that is not in a step's record
stops that step instead of waiting.

Approval gates ("user approved these settings") are not steps at all: the choice
is already a constant in the script that follows.

Stdlib only, so it starts without importing the agent stack.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

MANIFEST = "pipeline.json"
INPUTS = "raw_images"          # the project's copies of the input images (setup_analysis_workspace)
REPORT_BEGIN = "===IMAGENTJ_GROOVY_REPORT_BEGIN==="   # mirrors groovy_worker.py
REPORT_END = "===IMAGENTJ_GROOVY_REPORT_END==="
SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# the runner's own headlines, as opposed to script/Fiji chatter
PROGRESS = re.compile(r"\[\d+/\d+\] |PIPELINE FINISHED|Pipeline stopped|ERROR: ")

_current = None          # the step's process, for _on_stop


def rewrite(text: str, subs: dict) -> str:
    """Replace every old path prefix with its new one, in a single pass (longest first)
    so a replacement is never itself replaced."""
    olds = sorted((o for o in subs if o), key=len, reverse=True)
    if not olds:
        return text
    return re.sub("|".join(map(re.escape, olds)), lambda m: subs[m.group(0)], text)


def _present(path: str) -> bool:
    """A file, or a folder with something in it (an empty folder is not an output)."""
    return os.path.isfile(path) or (os.path.isdir(path) and any(os.scandir(path)))


def _carry(names: list, src_root: str, dst_root: str) -> str:
    """Copy a reused step's outputs into the new output folder. Returns an error or ''."""
    for rel in names:
        src, dst = os.path.join(src_root, rel), os.path.join(dst_root, rel)
        if not _present(src):
            return f"its saved output is missing: {src}"
        if src_root == dst_root or _present(dst):
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
    return ""


def _record_problem(step: dict, project_dir: str) -> str:
    """Why a step's recorded run cannot be replayed any more, or ''."""
    record = os.path.join(project_dir, step["replay"])
    try:
        with open(os.path.join(record, "record.json"), encoding="utf-8") as handle:
            recorded = json.load(handle).get("script_sha256")
        with open(os.path.join(project_dir, step["script"]), encoding="utf-8") as handle:
            current = hashlib.sha256(handle.read().encode("utf-8")).hexdigest()
    except (OSError, ValueError):
        return f"its recorded run is missing: {record}"
    if recorded != current:
        return ("the script was edited after the run its dialog answers were recorded "
                "from; run it once more in the agent and export the pipeline again")
    return ""


def _run_script(step: dict, script: str, orig_dir: str, cwd: str, project_dir: str,
                subs: dict, log) -> str:
    """Run one script, streaming its output. Returns an error or ''."""
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    groovy = script.endswith(".groovy")
    if groovy:
        cmd = [sys.executable, "-m", "imagentj.groovy_worker", script, step["name"]]
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [SRC_DIR, env.get("PYTHONPATH", "")]))
        env["IMAGENTJ_UNATTENDED"] = "1"           # an unanswered dialog fails, never hangs
        env.pop("IMAGENTJ_RECORD_DIR", None)
        if step.get("replay"):
            env["IMAGENTJ_REPLAY_DIR"] = os.path.join(project_dir, step["replay"])
            env["IMAGENTJ_REPLAY_SUBS"] = json.dumps(subs)
        if env.get("IMAGENTJ_BATCH_HEAP"):          # launched next to the app's own JVM
            env["IMAGENTJ_JVM_HEAP"] = env["IMAGENTJ_BATCH_HEAP"]
    else:
        interpreter = step.get("interpreter") or sys.executable
        if not os.path.exists(interpreter):
            return f"python environment not installed here: {interpreter}"
        cmd = [interpreter, script]
        # a rewritten copy lives elsewhere; keep sibling imports working
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [orig_dir, env.get("PYTHONPATH", "")]))
        if interpreter != sys.executable:           # cv2's Qt plugins break other envs
            env.pop("QT_QPA_PLATFORM_PLUGIN_PATH", None)
            env.pop("QT_PLUGIN_PATH", None)

    global _current
    proc = _current = subprocess.Popen(cmd, env=env, cwd=cwd, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, errors="replace")
    lines = []
    for line in proc.stdout:
        lines.append(line)
        log(line.rstrip("\n"))
    code = proc.wait()

    if not groovy:
        return "" if code == 0 else f"exit code {code}"
    # groovy_worker always exits 0; the verdict is in its report
    out = "".join(lines)
    if REPORT_BEGIN not in out or REPORT_END not in out:
        return f"Fiji exited without a report (code {code})"
    report = out.split(REPORT_BEGIN, 1)[1].split(REPORT_END, 1)[0]
    status = re.search(r"^STATUS: (\w+)", report, re.M)
    if status and status.group(1) in ("SUCCESS", "WARNING"):
        return ""
    problem = re.search(r"^REPLAY PROBLEM: (.+)$", report, re.M)
    if problem:
        return problem.group(1)
    return f"Fiji reported {status.group(1) if status else 'no status'}"


def run(project_dir: str, out: str = "", in_place: bool = False) -> int:
    project_dir = os.path.abspath(project_dir)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    if in_place:
        out = project_dir
    else:
        out = os.path.abspath(out) if out else os.path.join(project_dir, "pipeline_runs", stamp)
    with open(os.path.join(project_dir, MANIFEST), encoding="utf-8") as handle:
        manifest = json.load(handle)

    recorded_root = manifest["project_root"].rstrip("/")
    subs = {}
    if out != recorded_root:                         # new output folder, or the project moved
        subs[recorded_root] = out

    run_dir = os.path.join(out, "logs", f"pipeline_run_{stamp}")
    os.makedirs(run_dir, exist_ok=True)
    log_file = open(os.path.join(run_dir, "run.log"), "w", encoding="utf-8")

    def log(msg: str) -> None:
        print(msg, flush=True)
        log_file.write(msg + "\n")
        log_file.flush()

    def _on_stop(signum, _frame):
        # The GUI's Stop signals our whole process group. Collect the step's exit here:
        # once this process is gone it would be re-parented to the container's PID 1
        # (the app itself), which never reaps it, and linger as a zombie.
        if _current is not None and _current.poll() is None:
            try:
                _current.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _current.kill()
                _current.wait()
        log(f"Pipeline stopped — Stop was pressed. Log: {log_file.name}")
        sys.exit(128 + signum)
    signal.signal(signal.SIGTERM, _on_stop)

    if out != project_dir:
        # scripts expect the workspace folders the agent's setup created; mirror the empty tree
        for folder, subdirs, _ in os.walk(project_dir):
            subdirs[:] = [d for d in subdirs if d not in ("scripts", "logs", "archive", "pipeline_runs", "pipeline_replay")
                          and os.path.join(folder, d) != out]
            os.makedirs(os.path.join(out, os.path.relpath(folder, project_dir)), exist_ok=True)
        # scripts read the input copies at project paths that now point into `out`; they
        # are inputs, not results, so every run starts with them (no step has to carry them)
        inputs = os.path.join(project_dir, INPUTS)
        if os.path.isdir(inputs):
            shutil.copytree(inputs, os.path.join(out, INPUTS), dirs_exist_ok=True)

    if not manifest.get("verified"):
        log("NOTE: this pipeline was exported without a replay check.")
    steps = manifest["steps"]
    for number, step in enumerate(steps, 1):
        head = f"[{number}/{len(steps)}] {step['name']}"
        produces = step.get("produces", [])

        # "human" is what pipelines exported for new data called a hand-done step; on
        # the original data its saved work is reused, exactly like a frozen step
        if step.get("mode", "auto") in ("frozen", "human"):
            error = _carry(produces, project_dir, out)
            if error:
                log(f"{head}: FAILED — {error}")
                log(f"Pipeline stopped. Log: {log_file.name}")
                return 1
            log(f"{head}: skipped (frozen; outputs reused)")
            continue

        error = _record_problem(step, project_dir) if step.get("replay") else ""
        if error:
            log(f"{head}: FAILED — {error}")
            log(f"Pipeline stopped. Log: {log_file.name}")
            return 1
        log(f"{head}: running" + (" (replaying your recorded answers)" if step.get("replay") else ""))

        original = os.path.join(project_dir, step["script"])
        script = original
        preamble = step.get("preamble") or ""       # the imports the agent's runner pre-loads
        if subs or preamble:
            with open(original, encoding="utf-8") as handle:
                text = rewrite(handle.read(), subs)
            if preamble:
                text = preamble + "\n" + text
            script = os.path.join(run_dir, f"{number:02d}_{os.path.basename(original)}")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write(text)

        started = time.time()
        cwd = os.path.join(out, step.get("cwd") or "")
        os.makedirs(cwd, exist_ok=True)
        error = _run_script(step, script, os.path.dirname(original), cwd, project_dir, subs, log)
        if not error:
            missing = [rel for rel in produces if not _present(os.path.join(out, rel))]
            if missing:
                error = f"finished but did not produce: {', '.join(missing)}"
        if error:
            log(f"{head}: FAILED — {error}")
            log(f"Pipeline stopped. Log: {log_file.name}")
            return 1
        log(f"{head}: done in {time.time() - started:.0f}s")

    log(f"PIPELINE FINISHED — {len(steps)} steps. Outputs in {out}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("project_dir")
    parser.add_argument("--out", default="", help="write results here (default: <project>/pipeline_runs/<time>)")
    parser.add_argument("--in-place", action="store_true",
                        help="overwrite the project's own results instead of writing a new run folder")
    args = parser.parse_args()
    if args.in_place and args.out:
        parser.error("--in-place overwrites the original results; it cannot be combined with --out")
    if os.environ.get("IMAGENTJ_PIPELINE_GROUP") == "1":
        # Started by the GUI: lead a process group of our own, so Stop can end this run
        # together with the Fiji and Python processes it started (os.killpg). Not done
        # from a terminal, where it would take the run out of reach of Ctrl-C.
        os.setpgrp()
    sys.exit(run(args.project_dir, args.out, args.in_place))


if __name__ == "__main__":
    main()
