import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Annotated, Any, Callable, Optional

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest, AgentState
from langchain_core.messages import ToolMessage, SystemMessage, AIMessage, HumanMessage
from langgraph.types import Command
from langchain.agents.middleware import TodoListMiddleware

from .. import interject
from ..safety_filter import (
    filter_injected_blocks,
    find_sensitive_terms,
    is_bio_refusal,
    scrub_messages_report,
)


_log = logging.getLogger("imagentj")


def _truncate_tool_text(text: str, max_chars: int) -> str:
    """Bound one tool result while retaining both its summary and error tail."""
    if len(text) <= max_chars:
        return text

    marker_template = (
        "\n\n[TOOL OUTPUT TRUNCATED: original={original} characters, "
        "omitted={omitted}. Use a narrower query/path for more detail.]\n\n"
    )
    # Compute the marker twice because its own length depends on omitted digits.
    marker = marker_template.format(original=len(text), omitted=len(text) - max_chars)
    available = max(0, max_chars - len(marker))
    head_chars = (available * 3) // 4
    tail_chars = available - head_chars
    omitted = len(text) - head_chars - tail_chars
    marker = marker_template.format(original=len(text), omitted=omitted)
    available = max(0, max_chars - len(marker))
    head_chars = (available * 3) // 4
    tail_chars = available - head_chars
    return text[:head_chars] + marker + (text[-tail_chars:] if tail_chars else "")


def _bounded_tool_content(content, max_chars: int):
    """Return ToolMessage-compatible content no larger than ``max_chars``.

    Function-call outputs in this application are normally strings. For a list of
    content blocks, serialize the list only when it is too large; this preserves
    normal multimodal blocks while ensuring an oversized block cannot bypass the
    provider's per-output limit.
    """
    if isinstance(content, str):
        return _truncate_tool_text(content, max_chars)
    try:
        serialized = json.dumps(content, ensure_ascii=False, default=str)
    except Exception:
        serialized = str(content)
    if len(serialized) <= max_chars:
        return content
    return _truncate_tool_text(serialized, max_chars)


def _bounded_tool_message(message: ToolMessage, max_chars: int) -> ToolMessage:
    bounded = _bounded_tool_content(message.content, max_chars)
    if bounded is message.content or bounded == message.content:
        return message
    _log.warning(
        "tool output truncated before model call: tool=%s original_chars=%d limit=%d",
        getattr(message, "name", None) or "unknown",
        len(str(message.content)),
        max_chars,
    )
    if hasattr(message, "model_copy"):
        return message.model_copy(update={"content": bounded})
    return message.copy(update={"content": bounded})


class BioRefusalRetryMiddleware(AgentMiddleware):
    """Catch provider-side biological-risk refusals at the model boundary.

    A refusal here would otherwise unwind the whole agent loop. Retry up to
    twice per call and only re-raise the *original* refusal if the provider
    also refuses every reformulation.

    Mount this LAST in an agent's ``middleware`` list. Composition makes the
    first entry outermost (``langchain.agents.factory._chain_model_call_handlers``),
    so last means innermost: the request seen here already carries the skill
    catalogue that ``SkillsMiddleware`` appended, and ``handler(retry_req)``
    goes straight to the model without re-injecting it. Mounted anywhere else,
    rung 1 below would be undone before the retry left the stack.

    The rungs, matching what the evidence implicates (see
    :mod:`imagentj.safety_filter`):

    1. drop the injected skill catalogue from the system message, and strip
       reasoning state from the outgoing messages;
    2. additionally neutralise pathogen proper nouns in the message prose.

    A rung that would change nothing is skipped rather than spending a call on
    a byte-identical replay. The caller's stored history is never modified;
    every rewrite acts on a copy of this attempt's outgoing payload.
    """

    def wrap_model_call(self, request, handler):
        try:
            return handler(request)
        except Exception as exc:
            if not is_bio_refusal(exc):
                raise
            last_exc = exc

        for neutralize in (False, True):
            retry_req = self._reformulate(request, neutralize=neutralize)
            if retry_req is None:
                continue
            try:
                return handler(retry_req)
            except Exception as exc:
                if not is_bio_refusal(exc):
                    raise
                last_exc = exc
        # Bare `raise` here would be a RuntimeError("No active exception to
        # reraise") — the except blocks above have already exited — which would
        # then fail is_bio_refusal() downstream and lose the diagnosis.
        raise last_exc

    def _reformulate(self, request, *, neutralize: bool):
        """Build the retry request for one rung, or None if it changes nothing."""
        overrides = {}
        changed = []

        system_message = getattr(request, "system_message", None)
        blocks = list(getattr(system_message, "content_blocks", None) or [])
        kept, dropped = filter_injected_blocks(blocks)
        if dropped:
            overrides["system_message"] = SystemMessage(content_blocks=kept)
            changed.append(f"dropped injected section(s) {', '.join(dropped)!r}")

        messages = list(getattr(request, "messages", []) or [])
        if messages:
            if neutralize:
                terms = find_sensitive_terms(messages)
                if terms:
                    changed.append(
                        "neutralised "
                        + ", ".join(f"{term}×{n}" for term, n in sorted(terms.items()))
                    )
            scrubbed, stats = scrub_messages_report(messages, neutralize=neutralize)
            if stats["reasoning_dropped"]:
                changed.append(f"stripped {stats['reasoning_dropped']} reasoning block(s)")
            if stats["reasoning_dropped"] or stats["terms_replaced"]:
                overrides["messages"] = scrubbed

        if not overrides:
            return None
        _log.warning(
            "model call refused by biological-risk filter — retrying: %s",
            "; ".join(changed),
        )
        return request.override(**overrides)


class ToolOutputLimitMiddleware(AgentMiddleware):
    """Enforce a per-ToolMessage limit at production and again before model I/O.

    The second check is deliberate: it also sanitizes messages restored from an
    older checkpoint or emitted inside a LangGraph Command. The provider limit is
    10 MiB for one function-call output; the much lower default here protects the
    useful context window and cost as well as avoiding the hard API rejection.
    """

    def __init__(self, max_chars: int | None = None):
        super().__init__()
        configured = max_chars if max_chars is not None else int(
            os.environ.get("IMAGENTJ_MAX_TOOL_OUTPUT_CHARS", "100000")
        )
        self.max_chars = max(2_000, min(int(configured), 1_000_000))

    def wrap_tool_call(self, request: ToolCallRequest, handler):
        result = handler(request)
        if isinstance(result, ToolMessage):
            return _bounded_tool_message(result, self.max_chars)
        if isinstance(result, str):
            return _truncate_tool_text(result, self.max_chars)
        return result

    def wrap_model_call(self, request, handler):
        messages = list(request.messages)
        bounded = [
            _bounded_tool_message(message, self.max_chars)
            if isinstance(message, ToolMessage)
            else message
            for message in messages
        ]
        if any(new is not old for old, new in zip(messages, bounded)):
            request = request.override(messages=bounded)
        return handler(request)

try:  # py3.11+
    from typing import NotRequired
except ImportError:  # pragma: no cover
    from typing_extensions import NotRequired


# ── mode helpers ────────────────────────────────────────────────────────────
# The supervisor runs in one of several modes (advanced | quick | education),
# stored per-chat in graph state. "advanced" (or unset) is the full pipeline.

DEFAULT_MODE = "advanced"


def _state_mode(state) -> str:
    """Read the active mode from an agent state dict/object; default advanced."""
    if state is None:
        return DEFAULT_MODE
    if isinstance(state, dict):
        return state.get("mode") or DEFAULT_MODE
    return getattr(state, "mode", None) or DEFAULT_MODE


def _request_mode(request) -> str:
    return _state_mode(getattr(request, "state", None))


def _tool_name(t) -> str:
    """Best-effort name of a tool object / schema dict."""
    n = getattr(t, "name", None)
    if isinstance(n, str) and n:
        return n
    if isinstance(t, dict):
        return t.get("name") or (t.get("function") or {}).get("name") or ""
    return ""


class NarrationReminderMiddleware(AgentMiddleware):
    # Keeps the narration rule in the most-recent position on every turn so it
    # doesn't drift out of attention as tool history grows. Not persisted to state.
    # Only meaningful for the full pipeline, so it no-ops outside advanced mode.
    REMINDER = (
        """Reminder: before this turn's tool call(s), emit ONE short
        biologist-friendly sentence describing your intent. If a tool just
        returned, briefly acknowledge what came back in the same sentence
        (combine result + next intent — don't add a separate after-message)."""
    )

    def wrap_model_call(self, request, handler):
        if _request_mode(request) != "advanced":
            return handler(request)
        request = request.override(messages=list(request.messages) + [SystemMessage(content=self.REMINDER)])
        return handler(request)

class OptionNoteMiddleware(AgentMiddleware):
    """Tells the agent on every model call how one of the GUI's Agent Options is set.
    Read live, so a change applies from the next step. Only where `tool` is offered, so
    a mode without that tool (the tutor) never hears about it."""

    def __init__(self, tool: str, enabled: Callable[[], bool], on: str, off: str):
        super().__init__()
        self.tool, self.enabled, self.on, self.off = tool, enabled, on, off

    @property
    def name(self) -> str:
        # the agent refuses two middlewares of one name, and there is one per option
        return f"OptionNote_{self.tool}"

    def wrap_model_call(self, request, handler):
        if not any(_tool_name(t) == self.tool for t in request.tools or []):
            return handler(request)
        note = SystemMessage(content=self.on if self.enabled() else self.off)
        return handler(request.override(messages=list(request.messages) + [note]))


AUTO_PIPELINE_ON = (
    "AUTOMATIC PIPELINE COMPILATION: ON. When the analysis is finished, call "
    "export_pipeline yourself, without asking — in the full pipeline at Phase 6, in "
    "quick mode once the final script has run and its result is shown. Then tell "
    "the user the Run Pipeline button repeats it.")
AUTO_PIPELINE_OFF = (
    "AUTOMATIC PIPELINE COMPILATION: OFF. Do not call export_pipeline unless the "
    "user asks for a pipeline; skip the PIPELINE part of Phase 6.")
ENGAGEMENT_ON = (
    "ENGAGEMENT DURING SCRIPTS: ON. The user is at hand: a Fiji script may ask them "
    "through a dialog (GenericDialog, WaitForUserDialog) when a choice really needs a "
    "person, e.g. drawing a region. Their answers are recorded for the pipeline.")
ENGAGEMENT_OFF = (
    "ENGAGEMENT DURING SCRIPTS: OFF. The user is not available while scripts run. Ask "
    "imagej_coder for scripts with fixed values and no dialogs (no GenericDialog, "
    "WaitForUserDialog or prompts); choose sensible values yourself and say which in "
    "your summary. A script that opens a dialog is refused or stopped.")


class VisionOptionState(AgentState):
    """Per-chat Vision Judge setting persisted by the graph checkpointer."""
    vision_enabled: NotRequired[bool]


class VisionOptionMiddleware(AgentMiddleware):
    """Condition the composed system prompt and tools on per-chat Vision state."""

    state_schema = VisionOptionState

    def __init__(self, enabled_prompt: str, disabled_prompt: str):
        super().__init__()
        self.enabled_prompt = enabled_prompt
        self.disabled_prompt = disabled_prompt

    def _disable_vision_in_prompt(self, system_message):
        """Substitute only the supervisor base inside the composed prompt.

        Deep-agent builds the system message before user middleware runs. Replacing
        the known Vision-on base with its Vision-off variant preserves every rule
        deep-agent composed around it (filesystem, skills, tool-use guidance, etc.).
        """
        if system_message is None:
            return SystemMessage(content=self.disabled_prompt)

        original_content = getattr(system_message, "content", system_message)
        if isinstance(original_content, list):
            replaced = False
            combined_content = []
            for block in original_content:
                if isinstance(block, str) and not replaced and self.enabled_prompt in block:
                    block = block.replace(self.enabled_prompt, self.disabled_prompt, 1)
                    replaced = True
                elif isinstance(block, dict) and not replaced:
                    text = block.get("text")
                    if isinstance(text, str) and self.enabled_prompt in text:
                        block = {
                            **block,
                            "text": text.replace(self.enabled_prompt, self.disabled_prompt, 1),
                        }
                        replaced = True
                combined_content.append(block)
        else:
            text = str(original_content or "")
            combined_content = text.replace(
                self.enabled_prompt,
                self.disabled_prompt,
                1,
            )

        if hasattr(system_message, "model_copy"):
            return system_message.model_copy(update={"content": combined_content})
        if hasattr(system_message, "copy"):
            return system_message.copy(update={"content": combined_content})
        return SystemMessage(content=combined_content)

    def wrap_model_call(self, request, handler):
        state = getattr(request, "state", {}) or {}
        if isinstance(state, dict):
            enabled = bool(state.get("vision_enabled", False))
        else:
            enabled = bool(getattr(state, "vision_enabled", False))

        if enabled:
            return handler(request)

        overrides = {
            "system_message": self._disable_vision_in_prompt(
                getattr(request, "system_message", None)
            )
        }

        current_tools = list(getattr(request, "tools", None) or [])
        overrides["tools"] = [
            tool for tool in current_tools if _tool_name(tool) != "vlm_judge"
        ]

        return handler(request.override(**overrides))


# ── Multi-mode routing ──────────────────────────────────────────────────────

def _take_last(old, new):
    """Reducer: last write wins, and an empty update never clears what is set.

    Without a reducer these are LastValue channels, which refuse two writes in ONE
    superstep — `InvalidUpdateError: At key "mode": Can receive only one value per
    step`. That is reachable in normal use: `set_mode` returns a Command updating the
    key, and if the model emits two `set_mode` calls in a single assistant message
    (or a turn is stopped mid-flight and the replayed tool calls run alongside the
    retry) ToolNode executes them in parallel and both write. The run then dies on a
    mode switch — a bookkeeping detail — rather than on anything to do with the task.

    Order between parallel writes is not guaranteed, so "last" is arbitrary among
    them. That is fine here: any of the requested modes is a valid state, whereas
    crashing is not.
    """
    return old if new is None else new


class AgentModeState(AgentState):
    """State fields for multi-mode operation, persisted per-chat (thread)."""
    mode: NotRequired[Annotated[str, _take_last]]           # advanced | quick | education
    course_plan: NotRequired[Annotated[list, _take_last]]   # ordered chapter-id playlist
    course_progress: NotRequired[Annotated[dict, _take_last]]  # {current, completed, notes}


@dataclass
class ModeSpec:
    """How one mode differs from the base graph. Any field left None is kept as-is.

    prompt: a system-prompt string, or a callable(state)->str (so the prompt can
            embed live state, e.g. the student's progress). None => keep the
            deep-agent-composed prompt (used by "advanced").
    tools:  the exact tool subset to expose this turn. None => keep the full
            registered tool set. Tools MUST be registered on the graph at build;
            this only narrows what the model is offered.
    model:  an alternate chat model for this mode. None => keep the default.
    """
    prompt: Optional[Callable[[dict], str] | str] = None
    tools: Optional[list] = None
    model: Any = None
    # Tool NAMES to drop from whatever is offered this turn, WITHOUT replacing the
    # whole set — so deepagents-injected tools (todos, filesystem, skills) and every
    # other tool are preserved. Used by "advanced" to hide the education tools while
    # keeping its own tools + builtins. Ignored when `tools` is also set.
    exclude_tools: Optional[list] = None


class ModeMiddleware(AgentMiddleware):
    """Routes each model call to a ModeSpec based on state['mode'].

    Sits in the user-middleware slot, which is *inner* to the deep-agent's
    prompt-composing base middleware — so overriding `system_message` here
    replaces the composed prompt for non-advanced modes, and overriding `tools`
    narrows the offered tools. "advanced" (the default) typically passes through
    untouched, preserving the current behaviour exactly.
    """

    state_schema = AgentModeState

    def __init__(self, modes: dict[str, ModeSpec], default: str = DEFAULT_MODE):
        super().__init__()
        self.modes = modes
        self.default = default

    def wrap_model_call(self, request, handler):
        mode = _request_mode(request)
        spec = self.modes.get(mode) or self.modes.get(self.default)
        if spec is None:
            return handler(request)

        overrides: dict = {}
        if spec.prompt is not None:
            state = getattr(request, "state", {}) or {}
            prompt = spec.prompt(state) if callable(spec.prompt) else spec.prompt
            if prompt:
                overrides["system_message"] = SystemMessage(content=prompt)
        if spec.tools is not None:
            overrides["tools"] = spec.tools
        if spec.model is not None:
            overrides["model"] = spec.model

        # Name-based exclusion: filter the CURRENTLY offered tools instead of
        # replacing them, so builtins and everything else survive. If the offered
        # list can't be read (empty), skip rather than blanking the toolset.
        if spec.exclude_tools and spec.tools is None:
            current = list(getattr(request, "tools", None) or [])
            drop = set(spec.exclude_tools)
            kept = [t for t in current if _tool_name(t) not in drop]
            if kept and len(kept) != len(current):
                overrides["tools"] = kept

        if overrides:
            request = request.override(**overrides)
        return handler(request)


class SafeToolLoggerMiddleware(AgentMiddleware):
     def wrap_tool_call(self, request: ToolCallRequest, handler):
        print(f"[TOOL LOG] Calling tool: {request.tool_call['name']}")
        try:
            result = handler(request)
        except Exception as e:
            print(f"[TOOL ERROR] {request.tool_call['name']} raised: {e}")
            return ToolMessage( content=f"Tool {request.tool_call['name']} failed with error: {str(e)}", tool_call_id=request.tool_call["id"] )
     # Handle LangGraph control commands
        if isinstance(result, Command):
            print(f"[TOOL LOG] Tool {request.tool_call['name']} returned a Command: {result}")
            return result # Handle standard ToolMessage
        if isinstance(result, ToolMessage):
             print(f"[TOOL LOG] Tool {request.tool_call['name']} returned ToolMessage")
             return result # Handle None or raw values print(f"[TOOL LOG] Tool {request.tool_call['name']} returned raw result: {repr(result)}")
        if result is None:
            result = "None (no output)"
            return ToolMessage( content=str(result), tool_call_id=request.tool_call["id"] )


class PhaseGuardState(AgentState):
    # Phases the guard has already handled on THIS thread — either it reminded
    # the supervisor to read the file, or it confirmed the file was in context.
    # Lives in graph state (not scanned from messages) so it survives
    # ContextEditingMiddleware, which wipes the very tool-call args / results the
    # guard would otherwise inspect. State is per-thread via the checkpointer, so
    # a fresh conversation starts with an empty set and re-prompts as needed.
    phase_reminders_sent: NotRequired[list[str]]


class PhaseGuardMiddleware(AgentMiddleware):
    """
    Guardrail that nudges the supervisor ONCE when it appears to be operating in
    a pipeline phase without having read the matching phase skill file.

    Design choices:
      - Does NOT inject phase content. The supervisor must read the file
        itself via smart_file_reader. The middleware only adds a one-line
        reminder when a gap is detected.
      - Fires AT MOST ONCE per phase per conversation. The set of handled
        phases is kept in durable graph state (`phase_reminders_sent`), not
        re-derived from message history every turn — so the reminder does not
        repeat (and the supervisor does not re-read the same phase file) just
        because the original read scrolled past the lookback window or was
        stripped by context editing.
      - Phase detection: scans recent messages for the most-recent signal —
        update_state_ledger(phase=...) tool call, or any ledger output
        containing a "CURRENT PHASE: <X>" line. If neither is found, the
        guard is silent (no false positives early in a session).
      - "File was read" detection: scans recent messages for a smart_file_reader
        call naming the matching phase file. When found, the phase is marked
        handled so a later context-edit can't resurrect the nag.
      - Lookback is bounded so the guard stays fast as conversation grows.
    """

    state_schema = PhaseGuardState

    PHASES_DIR = "/app/skills/workflow/supervisor_pipeline_phases"

    PHASE_FILES = {
        "1":  "phase_1_gathering.md",
        "2":  "phase_2_planning.md",
        "3":  "phase_3_setup.md",
        "4a": "phase_4a_io_check.md",
        "4b": "phase_4b_processing.md",
        "4c": "phase_4c_statistics.md",
        "4d": "phase_4d_plotting.md",
        "5":  "phase_5_summarization.md",
        "6":  "phase_6_documentation.md",
        "7":  "phase_7_qa.md",
    }

    LOOKBACK = 30

    _PHASE_RE = re.compile(r"CURRENT PHASE:\s*([0-9a-z]+)", re.IGNORECASE)

    def before_model(self, state, runtime=None):
        # Numbered pipeline phases only exist in the full analysis pipeline;
        # stay silent in quick/education modes. This single mode check replaces
        # the old fast/full "track" gate: a single self-contained operation is
        # quick mode now, so it never reaches this middleware at all.
        if _state_mode(state) != "advanced":
            return None
        msgs = list(state.get("messages", []))
        already = list(state.get("phase_reminders_sent") or [])

        # Credit EVERY phase whose file was read in the recent window — including
        # a read-ahead for a phase not entered yet. Keying "handled" on the read
        # itself (not on the active phase at read time) is what stops a SECOND
        # read when the supervisor enters that phase later, after the original
        # read has scrolled out of the lookback window or been context-edited.
        handled = list(already)
        for pid, fname in self.PHASE_FILES.items():
            if pid not in handled and self._has_read_phase_file(msgs, fname):
                handled.append(pid)

        active_phase = self._detect_phase(msgs)
        phase_file = self.PHASE_FILES.get(active_phase) if active_phase else None

        if not phase_file or active_phase in handled:
            # Nothing to nudge about: no phase signal, an unknown phase id, or
            # the active phase's rules have already been seen. Persist any
            # newly-credited reads if the handled set actually grew.
            return {"phase_reminders_sent": handled} if handled != already else None

        reminder = SystemMessage(content=(
            f"[PHASE GUARD] You appear to be operating in Phase {active_phase} "
            f"without having read its rules in this conversation. Call "
            f"smart_file_reader('{self.PHASES_DIR}/{phase_file}') BEFORE "
            f"continuing with phase work. (This guard does not deliver the "
            f"rules itself; read the file yourself.)"
        ))
        # Mark handled in the SAME update so the reminder fires exactly once.
        return {"messages": [reminder], "phase_reminders_sent": handled + [active_phase]}

    def _detect_phase(self, msgs):
        """Most recent ledger phase signal wins. Skips '[not set]' sentinels."""
        for msg in reversed(msgs[-self.LOOKBACK:]):
            if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
                for tc in msg.tool_calls:
                    if tc.get("name") == "update_state_ledger":
                        p = tc.get("args", {}).get("phase")
                        if p:
                            return str(p).strip()
            if isinstance(msg, ToolMessage) and msg.content:
                m = self._PHASE_RE.search(str(msg.content))
                if m and not m.group(1).startswith("not"):
                    return m.group(1).strip()
        return None

    def _has_read_phase_file(self, msgs, phase_filename):
        """True if smart_file_reader was called/returned for the phase file."""
        for msg in reversed(msgs[-self.LOOKBACK:]):
            if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
                for tc in msg.tool_calls:
                    if tc.get("name") == "smart_file_reader":
                        # smart_file_reader's parameter is `file_path` (not
                        # `path`); accept either so a renamed tool still works.
                        args = tc.get("args", {}) or {}
                        path = str(args.get("file_path") or args.get("path") or "")
                        if phase_filename in path:
                            return True
            if isinstance(msg, ToolMessage) and msg.content:
                if phase_filename in str(msg.content):
                    return True
        return False


class NapariComputeGuardMiddleware(AgentMiddleware):
    """
    Reject heavy compute sent to napari's ``execute_code`` before it runs.

    ``mcp__napari_mcp__execute_code`` runs its payload on napari's MAIN Qt THREAD,
    wrapped in a hard IMAGENTJ_MCP_TOOL_TIMEOUT_SECONDS (90 s) timeout. Putting a
    model build, an embedding precompute, or a segmentation in there fails twice
    over: the event loop stalls (viewer AND the whole VNC desktop freeze, with no
    progress bar), and the call dies with TimeoutError while the work keeps running
    invisibly inside the server — leaving, e.g., a half-written checkpoint.

    The same code in python_data_analyst with ``# imagentj-env: napari-mcp`` runs in
    a supervised subprocess: IMAGENTJ_SCRIPT_HARD_TIMEOUT (7200 s), plus stop-button
    and memory-watchdog coverage. Same conda env, so identical models and results.

    The skills document this rule, but documentation is advice. This guard makes it
    an actual constraint: the offending call never reaches the viewer, and the model
    gets back a ToolMessage naming the correct two-step route instead of a 90-second
    hang it cannot learn from.

    Deliberately narrow — it blocks only the known-heavy micro_sam entry points, so
    display work (add_image / add_labels / list_layers / screenshot) is untouched.
    Opening an annotator is allowed IF it passes ``embedding_path=`` (embeddings then
    load from the cache instead of being computed on the Qt thread).

    Escape hatch, matching this codebase's other magic-comment overrides
    (``# imagentj-env:``, ``// imagentj-exec:``)::

        # imagentj-allow-heavy: <why this is safe here>
    """

    # mcp_host_tools namespaces MCP tools as mcp__<server>__<tool>, so the napari
    # server's code-exec tool is mcp__napari_mcp__execute_code. Match loosely so a
    # renamed server ("napari", "napari-mcp", …) is still covered.
    _TARGET_TOOL_RE = re.compile(r"napari.*execute_code", re.IGNORECASE)

    _OVERRIDE_RE = re.compile(r"^\s*#\s*imagentj-allow-heavy:", re.IGNORECASE | re.MULTILINE)

    # Always heavy: each one downloads weights, builds a model, or runs per-pixel
    # inference. None of these belong on the GUI thread under any circumstances.
    _ALWAYS_HEAVY = {
        "get_predictor_and_segmenter": "builds/downloads a SAM model",
        "automatic_instance_segmentation": "runs full instance segmentation",
        "precompute_state": "computes image embeddings",
        "get_sam_model": "builds/downloads a SAM model",
        "train_sam": "trains a model",
        "get_trainable_sam_model": "builds a trainable model",
        "train_instance_segmentation": "trains a model",
    }

    # Heavy only when it would compute embeddings inline, i.e. no embedding_path.
    _ANNOTATORS = ("annotator_2d", "annotator_3d", "annotator_tracking",
                   "image_series_annotator", "image_folder_annotator")

    def _code_from(self, args) -> str:
        """Concatenate the string args — the payload key varies across MCP servers."""
        if isinstance(args, str):
            return args
        if not isinstance(args, dict):
            return ""
        # Prefer the conventional keys, but fall back to every string value so a
        # server using an unexpected parameter name is still inspected.
        for key in ("code", "python_code", "script", "source"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return "\n".join(v for v in args.values() if isinstance(v, str))

    def _violation(self, code: str):
        """Return (symbol, why) for the first heavy call found, else None."""
        for symbol, why in self._ALWAYS_HEAVY.items():
            # Match a call, not a bare mention, so an explanatory comment or a
            # string naming the function doesn't trip the guard.
            if re.search(rf"\b{re.escape(symbol)}\s*\(", code):
                return symbol, why
        for symbol in self._ANNOTATORS:
            if re.search(rf"\b{re.escape(symbol)}\s*\(", code) and "embedding_path" not in code:
                return symbol, "computes embeddings inline (no embedding_path= given)"
        return None

    def wrap_tool_call(self, request: ToolCallRequest, handler):
        tool_name = request.tool_call.get("name", "") or ""
        if not self._TARGET_TOOL_RE.search(tool_name):
            return handler(request)

        code = self._code_from(request.tool_call.get("args"))
        if not code or self._OVERRIDE_RE.search(code):
            return handler(request)

        found = self._violation(code)
        if not found:
            return handler(request)

        symbol, why = found
        print(f"[NAPARI GUARD] blocked {symbol}() in {tool_name} — {why}")
        return ToolMessage(
            content=(
                f"BLOCKED: `{symbol}()` {why}, and this tool runs on napari's main Qt "
                f"thread under a 90 s timeout. Running it here freezes the viewer and "
                f"the whole VNC desktop, then times out while the work continues "
                f"invisibly in the server.\n\n"
                f"Route it through python_data_analyst instead — same conda env, "
                f"7200 s limit, stop-button and memory-watchdog covered:\n\n"
                f"  STEP 1 (python_data_analyst, first line `# imagentj-env: napari-mcp`):\n"
                f"    do the compute and WRITE THE RESULT TO DISK — a label TIFF for\n"
                f"    segmentation, or an embedding cache via\n"
                f"    micro_sam.precompute_state.precompute_state(..., output_path=...).\n\n"
                f"  STEP 2 (this tool, once step 1 finishes):\n"
                f"    load that file and display it — tifffile.imread(...) then\n"
                f"    viewer.add_labels(...). To open the annotator, pass\n"
                f"    embedding_path=<the cache from step 1> so it loads instead of computes.\n\n"
                f"See skills/napari/micro_sam/SKILL.md -> Backend B for both patterns. "
                f"If this really must run in-viewer, add a first line "
                f"`# imagentj-allow-heavy: <reason>` to override."
            ),
            tool_call_id=request.tool_call.get("id", ""),
            status="error",
        )


class TodoDisplayMiddleware(TodoListMiddleware):
    def on_end(self, input, output, **kwargs):
        todos = getattr(self, "todos", [])
        if todos:
            formatted = "\n🧠 **Agent Plan / To-Do List:**\n" + "\n".join(
                [f"{i+1}. {t if isinstance(t, str) else t.get('task', str(t))}" for i, t in enumerate(todos)]
            )
            output["content"] += "\n\n" + formatted
        return output


class InterjectMiddleware(AgentMiddleware):
    """Deliver notes the user typed WHILE the agent was running.

    The GUI parks them in :mod:`imagentj.interject`; this drains them at the next
    model turn and returns them as a state update, so LangGraph merges and
    checkpoints them. That matters: the note becomes a real message in the
    thread's history rather than a decoration on one model call, so it is visible
    to every later turn, to context editing, and to the transcript on reload.

    Returning ``{"messages": [...]}`` from ``before_model`` is the same mechanism
    PhaseGuardMiddleware already uses for its reminder.

    Notes are delivered as HumanMessage, not SystemMessage: they ARE the user
    speaking, and dressing them as system text would let the model treat them as
    infrastructure noise it can skip.
    """

    def before_model(self, state, runtime=None):
        notes = interject.drain(interject.active_thread())
        if not notes:
            return None
        _log.info("delivering %d queued user note(s) to the agent", len(notes))
        interject._notify(
            f"Your note{'s' if len(notes) > 1 else ''} reached the agent just now — "
            f"it will take {'them' if len(notes) > 1 else 'it'} into account before "
            f"the next step."
        )
        return {
            "messages": [
                HumanMessage(content=(
                    "[NOTE FROM THE USER, sent while you were working — read it "
                    "before your next action and adjust if it changes the plan]\n"
                    + note
                ))
                for note in notes
            ]
        }
