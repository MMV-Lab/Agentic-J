import os
import json
import uuid
from datetime import datetime

CHATS_DIR = os.environ.get("CHAT_DATA_PATH", "/app/data/chats")
INDEX_FILE = os.path.join(CHATS_DIR, "index.json")


def _extract_text(content) -> str:
    """Extract plain text from a message content field (str or list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return " ".join(parts)
    return ""


class ChatHistoryManager:
    def __init__(self):
        os.makedirs(CHATS_DIR, exist_ok=True)
        self._index = self._load_index()

    # ------------------------------------------------------------------
    # Index helpers
    # ------------------------------------------------------------------

    def _load_index(self) -> dict:
        if os.path.exists(INDEX_FILE):
            try:
                with open(INDEX_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def _save_index(self):
        with open(INDEX_FILE, "w", encoding="utf-8") as f:
            json.dump(self._index, f, indent=2)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_thread(self) -> str:
        """Generate a new thread ID and register it in the index."""
        thread_id = str(uuid.uuid4())
        now = datetime.now().isoformat()
        self._index[thread_id] = {
            "title": "New Chat",
            "created_at": now,
            "last_updated": now,
        }
        self._save_index()
        return thread_id

    def list_threads(self) -> list[tuple[str, dict]]:
        """Return [(thread_id, metadata), ...] sorted newest-first."""
        return sorted(
            self._index.items(),
            key=lambda x: x[1].get("last_updated", ""),
            reverse=True,
        )

    def update_title(self, thread_id: str, first_message: str):
        """Set a human-readable title from the first user message."""
        if thread_id not in self._index:
            return
        title = first_message[:52].rstrip()
        if len(first_message) > 52:
            title += "…"
        self._index[thread_id]["title"] = title
        self._index[thread_id]["last_updated"] = datetime.now().isoformat()
        self._save_index()

    def get_setting(self, thread_id: str, key: str, default=None):
        """A per-chat option stored with the chat (e.g. a setting fixed for it)."""
        return self._index.get(thread_id, {}).get(key, default)

    def set_setting(self, thread_id: str, key: str, value) -> None:
        if thread_id not in self._index:
            return
        self._index[thread_id][key] = value
        self._save_index()

    def touch_thread(self, thread_id: str):
        """Bump last_updated so the thread floats to the top of the list."""
        if thread_id not in self._index:
            return
        self._index[thread_id]["last_updated"] = datetime.now().isoformat()
        self._save_index()

    def get_messages_for_display(self, supervisor, thread_id: str) -> list:
        """
        Pull the full message list from the LangGraph checkpoint state.
        Returns a list of LangChain BaseMessage objects (or an empty list on
        failure / no history yet).
        """
        return self.get_state_values(supervisor, thread_id).get("messages", [])

    def get_state_values(self, supervisor, thread_id: str) -> dict:
        """Return the persisted LangGraph state values for one chat thread."""
        import logging
        _log = logging.getLogger("imagentj")
        try:
            config = {"configurable": {"thread_id": thread_id}}
            _log.debug(f"[ChatHistory] calling supervisor.get_state for thread {thread_id}")
            state = supervisor.get_state(config)
            _log.debug(f"[ChatHistory] state={state!r}")
            if state is None:
                _log.debug("[ChatHistory] state is None")
                return {}
            values = dict(state.values or {})
            _log.debug(f"[ChatHistory] returning state keys={list(values)}")
            return values
        except Exception as e:
            import traceback
            _log.error(f"[ChatHistory] Could not load thread {thread_id}: {e}\n{traceback.format_exc()}")
            print(f"[ChatHistory] Could not load thread {thread_id}: {e}")
            return {}

    def format_messages_as_html(self, messages: list) -> str:
        """
        Convert a list of LangChain messages into HTML snippets ready to be
        appended to a QTextEdit.  Returns a single HTML string.
        """
        lines = []
        for msg in messages:
            msg_type = getattr(msg, "type", "") or ""
            content = _extract_text(getattr(msg, "content", ""))
            tool_calls = getattr(msg, "tool_calls", None) or []

            if msg_type == "human":
                if content:
                    lines.append(f"<p><b>You:</b> {content}</p>")

            elif msg_type == "ai":
                # Only show text responses, not pure tool-dispatch messages
                if content and not tool_calls:
                    lines.append(f"<p>{content}</p>")
                elif tool_calls:
                    for tc in tool_calls:
                        name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", "")
                        lines.append(
                            f"<p><i style='color:#7f8c8d;'>[Called tool: {name}]</i></p>"
                        )

            # tool / system messages are intentionally omitted from display

        return "\n".join(lines)
