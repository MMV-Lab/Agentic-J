"""Whether a one-click pipeline run (the GUI's Run Pipeline button) is in progress.

Set by the GUI around the run and read by the agent's tools. The run is its own
process with its own Fiji JVM, so the chat stays usable meanwhile — but a Fiji script
the agent started then would add another JVM beside the app's (half the container's
memory) and the pipeline's (a quarter): a batch worker's quarter on top fills the
container, and a container OOM takes the whole app down. So execute_script refuses
Groovy until the run ends, and export_pipeline refuses to rewrite the pipeline
underneath it.

Stdlib only; one GUI process, so a module-level value is the whole registry.
"""

import os
import threading
from typing import Optional

_lock = threading.Lock()
_project: Optional[str] = None


def started(project: str) -> None:
    global _project
    with _lock:
        _project = project


def finished() -> None:
    global _project
    with _lock:
        _project = None


def running() -> Optional[str]:
    """The project folder whose pipeline is running, or None."""
    with _lock:
        return _project


def busy_message(action: str) -> Optional[str]:
    """The tool result for `action` while a pipeline runs, or None when none does."""
    project = running()
    if project is None:
        return None
    name = os.path.basename(project.rstrip("/"))
    return (f"SUMMARY: NOT STARTED — the user is re-running the pipeline of {name} "
            f"(Run Pipeline button)\nSTATUS: ERROR\n"
            f"{action} has to wait until that run ends: it runs its own Fiji, and another "
            f"Fiji beside it can exhaust the container's memory. This is not a bug in "
            f"your script — do not debug or edit anything because of it. Tell the user "
            f"you will continue once the pipeline has finished (a note arrives in this "
            f"chat when it does), or that they can end it with Stop. Questions can still "
            f"be answered, and Python scripts still run.")
