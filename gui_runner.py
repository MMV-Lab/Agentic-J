"""ImagentJ GUI — chat bubbles + per-conversation usage tracking."""

import sys
sys.path.insert(0, 'src')
import os
import re
import json
import time
import html as html_module
import logging
import jpype
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout,
    QTextEdit, QPushButton, QLabel, QListWidget,
    QSplitter, QScrollArea, QMessageBox, QListWidgetItem,
    QSizePolicy, QFrame, QGroupBox,
    QDialog, QDialogButtonBox, QPlainTextEdit, QCheckBox,
)
from PySide6.QtCore import QObject, Signal, Slot, QThread, Qt, QSize, QEvent, QTimer
from queue import Queue

from imagentj.agents import init_agent, set_auto_pipeline, set_qa_enabled
from imagentj.tools.script_tools import _is_unattended_mode
from imagentj.imagej_context import get_ij
from imagentj.chat_history import ChatHistoryManager
import imagentj.stop_signal as stop_signal
from imagentj import interject
from imagentj import detached
from imagentj import pipeline_status
from imagentj import run_control
from imagentj import watchdog
from imagentj.safety_filter import is_bio_refusal

from imagentj.benchmark_gui_hooks import is_benchmark_mode, setup_benchmark_gui

logging.basicConfig(
    filename="/app/data/agentic-j_debug.log",
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(message)s",
    force=True,
)
log = logging.getLogger("imagentj")

SCRIPTS_DIR = os.path.join(os.path.dirname(__file__), "scripts/saved_scripts")

intro_message = """Hello I am ImageJ agent, some call me Agentic-J :)
I can design a step-by-step protocol and, if useful, generate a runnable Groovy macro (and execute/test it if you want).

To get started, please share:
- **Goal:** what you want measured/segmented/processed/counted etc.
- **Image details:** 1-2 sample images (file type), single image or batch?
- **File location:** file/folder path or is the image open in the window.
- **Outputs:** tables/measurements, labeled masks/overlays, ROIs, saved images, what format.
- **Solving approach (UI/script):** do you want to go click-by-click via user interface or do you want scripts to run in the background for you?
- **Plugin preference:** are there specific plugin/models you want to use.

If you're unsure, tell me what task do you want to solve and provide one representative image."""

os.environ["LANGCHAIN_CALLBACKS_BACKGROUND"] = "true"

# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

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


# Tool calls that mean a chat's planning has begun (advanced: the Phase 2 instructions
# are opened; quick: the first plugin choice or script). From then on the scripts are
# designed around "Engagement during scripts", so the chat keeps the setting it had.
_PLANNING_TOOLS = {"plugin_manager", "imagej_coder", "python_data_analyst", "execute_script"}


def _starts_planning(name: str, args) -> bool:
    return name in _PLANNING_TOOLS or (
        name == "smart_file_reader" and "phase_2_planning" in str(args))


_DETACHED_DONE = re.compile(r'\[DETACHED RUN FINISHED\] (.+?) — took (.+?)\.\n')
_PIPELINE_NOTE = "[Automatic note — no reply needed] "
_USER_NOTE = re.compile(r'\[NOTE FROM THE USER, sent while you were working[^\]]*\]\n')
_ATTACHED = "\n\n[SYSTEM: The user has attached the following files/folders]:\n"


def _history_bubbles(content: str) -> list:
    """The (role, text) bubbles a stored human message is shown as when a chat is
    reopened: what the live chat showed, not the text the agent was handed. Results of
    background runs and the app's own notes are messages to the agent too, but the
    user saw only a one-line status for them."""
    done = _DETACHED_DONE.match(content)
    if done:
        return [('system', f"Process “{done.group(1)}” finished (took {done.group(2)}).")]
    if content.startswith(_PIPELINE_NOTE):
        if "started a re-run" in content:
            return [('system', "Pipeline run started.")]
        outcome = re.search(r'original data\) (.+?)(?: Fiji scripts|$)', content, re.S)
        said = outcome.group(1) if outcome else "ended."
        # the capitals are emphasis for the agent
        said = said.replace("was STOPPED", "was stopped", 1).replace("FAILED:", "failed:", 1)
        return [('system', "Pipeline run " + said)]
    note = _USER_NOTE.match(content)
    if note:
        return [('user', content[note.end():])]
    text, _, files = content.partition(_ATTACHED)
    if not files:
        return [('user', content)]
    names = ", ".join(os.path.basename(line[2:]) for line in files.splitlines()
                      if line.startswith("- "))
    return [('user', text or '[Attached Files]'), ('system', f"Sent with: {names}")]


def _md_to_html(text: str) -> str:
    """Convert plain/markdown text to HTML suitable for a QLabel."""
    escaped = html_module.escape(text)
    lines = escaped.split('\n')

    result: list[str] = []
    in_code = False
    code_lines: list[str] = []

    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.startswith('```'):
            if not in_code:
                in_code = True
                code_lines = []
            else:
                in_code = False
                code_html = '<br>'.join(code_lines)
                result.append(
                    '<div style="background:#2b2b2b; color:#f8f8f2; '
                    'padding:10px; border-radius:6px; font-family:monospace; '
                    f'margin:6px 0;">{code_html}</div>'
                )
            continue

        if in_code:
            code_lines.append(line)
            continue

        # Table: a |-row followed by its |---|---:| separator row
        if line.lstrip().startswith('|') and i < len(lines) and _TABLE_RULE.match(lines[i]):
            rows, rule = [line], lines[i]
            i += 1
            while i < len(lines) and lines[i].lstrip().startswith('|'):
                rows.append(lines[i])
                i += 1
            result.append(_md_table(rows, rule))
            continue

        # Headings → bold (same size as body text)
        if line.startswith('### '):
            result.append(f'<b>{line[4:]}</b>')
            continue
        if line.startswith('## '):
            result.append(f'<b>{line[3:]}</b>')
            continue
        if line.startswith('# '):
            result.append(f'<b>{line[2:]}</b>')
            continue
        # Horizontal rules → dropped
        if re.fullmatch(r'[-*_]{3,}', line.strip()):
            continue

        # List items → bullet (before emphasis, or "* item" turns italic)
        bullet = re.match(r'( *)[-*] (.*)', line)
        if bullet:
            line = '&nbsp;' * len(bullet.group(1)) + '• ' + bullet.group(2)

        result.append(_md_inline(line))

    # Qt starts a table on a line of its own: the break before it would add an empty
    # line (the one after it is absorbed), so blank lines in the text space it evenly
    return '<br>'.join(result).replace('<br><table', '<table')


def _md_inline(line: str) -> str:
    """Code spans, links, bold and italic within one line."""
    # Inline code is set aside first: `*.tif` must not start an italic span
    spans: list[str] = []

    def _keep(html: str) -> str:
        spans.append(html)
        return f'\x00{len(spans) - 1}\x00'

    line = re.sub(r'sandbox:(?=/)', '', line)
    line = re.sub(r'`([^`]+)`', lambda m: _keep(_code_span(m.group(1))), line)
    line = _LINK.sub(lambda m: _md_link(m, _keep), line)
    line = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', line)
    line = re.sub(r'\*(.+?)\*', r'<i>\1</i>', line)
    while '\x00' in line:                          # a kept link may hold a kept code span
        line = re.sub(r'\x00(\d+)\x00', lambda m: spans[int(m.group(1))], line)
    return line


_TABLE_RULE = re.compile(r'^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$')


def _table_cells(row: str) -> list:
    row = row.strip().removeprefix('|').removesuffix('|')
    return [cell.strip().replace('\\|', '|') for cell in re.split(r'(?<!\\)\|', row)]


def _md_table(rows: list, rule: str) -> str:
    """A markdown table (header row, then body rows) as a Qt rich-text table, with the
    column alignment the |:---|---:| rule asks for."""
    aligns = ['center' if c.startswith(':') and c.endswith(':') else
              'right' if c.endswith(':') else 'left'
              for c in _table_cells(rule)]
    header, body = rows[0], rows[1:]
    width = len(_table_cells(header))

    def _row(cells, tag, shade):
        cells = (cells + [''] * width)[:width]
        bg = f' bgcolor="{shade}"' if shade else ''
        return f'<tr{bg}>' + ''.join(
            f'<{tag} align="{aligns[n] if n < len(aligns) else "left"}">{_md_inline(c)}</{tag}>'
            for n, c in enumerate(cells)) + '</tr>'

    html = [_row(_table_cells(header), 'th', '#d5dbdb')]
    html += [_row(_table_cells(r), 'td', '#f8f9f9' if n % 2 else '') for n, r in enumerate(body)]
    return ('<table cellspacing="0" cellpadding="4" style="margin:4px 0;">'
            + ''.join(html) + '</table>')


_LINK = re.compile(r'\[([^\]\n]+)\]\(([^)\s]+)\)')


def _code_span(text: str) -> str:
    return ('<code style="background:rgba(0,0,0,0.12); padding:1px 4px; '
            f'border-radius:3px; font-family:monospace;">{text}</code>')


def _md_link(match, keep) -> str:
    """A markdown link: a web address stays clickable; a file (models write these as
    "sandbox:/app/..." links) shows its path, since a click has nothing to open it with."""
    label, target = match.group(1), match.group(2)
    if re.match(r'https?://', target):
        return keep(f'<a href="{target}">{label}</a>')
    path = re.sub(r'^(sandbox:|file://)', '', target)
    return f'{label} ' + keep(_code_span(path))


# ---------------------------------------------------------------------------
# Chat bubble widgets
# ---------------------------------------------------------------------------

class _BubbleLabel(QLabel):
    """QLabel that lets its parent layout freely constrain its width.

    Also pads its reported height by a few px: QLabel's own heightForWidth()/
    sizeHint() for word-wrapped rich text can undercount by a couple of pixels,
    most visibly on a wrapped line that mixes bold and plain spans (e.g. markdown
    **bold**, common in these messages) — Qt's own document layout renders that
    line slightly taller than the hint it reports. Since a widget always clips
    its own painting to its allotted rect, the shortfall clips that line's
    descenders against the bubble's bottom edge. A small fixed safety margin
    absorbs the discrepancy regardless of its exact per-line cause.
    """
    _HEIGHT_SLACK = 6  # px

    def minimumSizeHint(self):
        sh = super().minimumSizeHint()
        return QSize(1, sh.height() + self._HEIGHT_SLACK)

    def heightForWidth(self, width):
        return super().heightForWidth(width) + self._HEIGHT_SLACK

    def sizeHint(self):
        sh = super().sizeHint()
        return QSize(sh.width(), sh.height() + self._HEIGHT_SLACK)


class MessageBubble(QFrame):
    """A single chat message rendered as a styled bubble."""

    _STYLES = {
        'user':   dict(bg='#2980b9', fg='white',   align='right', label='You'),
        'ai':     dict(bg='#ecf0f1', fg='#2c3e50', align='left',  label='AI'),
        'system': dict(bg='transparent', fg='#7f8c8d', align='left', label=None),
        'error':  dict(bg='#fdecea', fg='#c0392b',  align='left',  label='Error'),
        'pipeline': dict(bg='#ecf0f1', fg='#2c3e50', align='left', label='Pipeline'),
    }

    def __init__(self, text: str, role: str = 'ai', parent=None):
        super().__init__(parent)
        self.role = role
        s = self._STYLES.get(role, self._STYLES['system'])

        outer = QHBoxLayout(self)
        outer.setContentsMargins(4, 2, 4, 2)
        outer.setSpacing(0)

        self._label = _BubbleLabel()
        self._label.setWordWrap(True)
        self._label.setTextFormat(Qt.RichText)
        self._label.setTextInteractionFlags(
            Qt.TextSelectableByMouse
            | Qt.TextSelectableByKeyboard
            | Qt.LinksAccessibleByMouse
        )
        self._label.setOpenExternalLinks(True)
        self._label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)

        if s['bg'] != 'transparent':
            self._label.setStyleSheet(
                f"background-color:{s['bg']}; color:{s['fg']}; "
                "border-radius:10px; padding:8px 12px; font-size:13px;"
            )
        else:
            self._label.setStyleSheet(
                f"color:{s['fg']}; font-size:11px; font-style:italic; padding:2px 8px;"
            )

        outer.addWidget(self._label)
        self._label_prefix = s['label']
        self.update_text(text)

    def update_text(self, text: str):
        try:
            # Guard: C++ widget may have been deleted during shutdown
            self._label.isVisible()
        except RuntimeError:
            return
        body = _md_to_html(text)
        content = f'<b>{self._label_prefix}:</b> {body}' if self._label_prefix else body
        if self.role == 'user':
            self._label.setText(f'<div align="right">{content}</div>')
        else:
            self._label.setText(content)
        # Streamed updates keep replacing this same label's text as tokens arrive;
        # force the layout to re-check its size hint each time rather than trust
        # a cached one from an earlier, shorter version of this bubble.
        self._label.updateGeometry()
        self.updateGeometry()


class ChatScrollArea(QWidget):
    """Scrollable container for MessageBubble widgets."""
 
    def __init__(self, parent=None):
        super().__init__(parent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
 
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("QScrollArea { border: none; background: white; }")
 
        self._container = QWidget()
        self._container.setStyleSheet("background: white;")
        self._msg_layout = QVBoxLayout(self._container)
        self._msg_layout.setContentsMargins(2,2,2,2)
        self._msg_layout.setSpacing(6)
        self._msg_layout.setAlignment(Qt.AlignTop)
        self._last_bubble = None

        self._scroll.setWidget(self._container)
        outer.addWidget(self._scroll)
 
    def resizeEvent(self, event):
        super().resizeEvent(event)
        vp_w = self._scroll.viewport().width()
        if vp_w > 0:
            self._container.setMaximumWidth(vp_w)
 
    def scroll_to_bottom(self, widget: "MessageBubble | None" = None):
        """Scroll to make `widget` visible, or to the last bubble if None.

        Uses ensureWidgetVisible so we land on actual content rather than the
        empty space Qt leaves below AlignTop layouts in a resizable scroll area.
        The zero-delay timer defers the call until after Qt's layout pass.
        """
        def _do_scroll():
            target = widget or self._last_bubble
            if target is not None:
                try:
                    self._scroll.ensureWidgetVisible(target)
                except RuntimeError:
                    pass  # widget deleted during shutdown
        QTimer.singleShot(0, _do_scroll)

    def add_message(self, role: str, text: str, *, auto_scroll: bool = True) -> MessageBubble:
        bubble = MessageBubble(text, role)
        self._msg_layout.addWidget(bubble)
        self._last_bubble = bubble
        if auto_scroll:
            self.scroll_to_bottom(bubble)
        return bubble
 
    def clear_messages(self):
        self._last_bubble = None
        while self._msg_layout.count() > 0:
            item = self._msg_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()


class SubagentHeartbeatTimer:
    """Cycles through plausible sub-step messages while a subagent tool is running.
 
    Because subagents are called synchronously (no streaming), we can't receive
    their internal tool calls.  This timer fires every INTERVAL ms and updates
    the status bubble with the next message in the sequence, giving the user
    visual evidence that work is happening.
    """
 
    INTERVAL = 5000   # ms between message rotations
 
 
    # Messages shown while each long-running subagent is in flight.
    # Each list is cycled in order and then repeated.
    STEPS: dict[str, list[str]] = {
        "imagej_coder": [
            "Bio-Imaging Specialist is checking past lessons learned…",
            "Bio-Imaging Specialist is searching ImageJ documentation…",
            "Bio-Imaging Specialist is verifying the Java API…",
            "Bio-Imaging Specialist is writing the Groovy script…",
            "Bio-Imaging Specialist is adding error handling…",
            "Bio-Imaging Specialist is saving the script…",
        ],
        "imagej_debugger": [
            "Debugger is reading the faulty script…",
            "Debugger is checking previous failure history…",
            "Debugger is inspecting the Java API for the correct signature…",
            "Debugger is applying the minimal fix…",
            "Debugger is saving the repaired script…",
        ],
        "python_data_analyst": [
            "Data Scientist is inspecting the CSV structure…",
            "Data Scientist is checking previous script versions…",
            "Data Scientist is selecting appropriate statistical tests…",
            "Data Scientist is writing the analysis script…",
            "Data Scientist is adding publication-quality plot settings…",
            "Data Scientist is saving the script…",
        ],
        "vlm_judge": [
            "Vision Judge is preparing the image preview…",
            "Vision Judge is building the comparison panel…",
            "Vision Judge is inspecting visible structures…",
            "Vision Judge is evaluating the expected output…",
            "Vision Judge is compiling the visual handoff…",
        ],
        "qa_reporter": [
            "QA Agent is scanning the project folder…",
            "QA Agent is reading script documentation…",
            "QA Agent is reading CSV output headers…",
            "QA Agent is evaluating workflow checklist items…",
            "QA Agent is evaluating image publishing checklist items…",
            "QA Agent is writing the QA report…",
        ],
    }
 
    def __init__(self, tool_name: str, set_status_fn):
        """
        Args:
            tool_name:     one of the keys in STEPS
            set_status_fn: callable(str) — updates the status bubble
        """
        self._steps    = self.STEPS.get(tool_name, [f"Running {tool_name}…"])
        self._set      = set_status_fn
        self._idx      = 0
        self._timer    = QTimer()
        self._timer.setInterval(self.INTERVAL)
        self._timer.timeout.connect(self._tick)
 
    def start(self):
        """Show the first message immediately, then start rotating."""
        self._idx = 0
        self._set(self._steps[0])
        if len(self._steps) > 1:
            self._timer.start()
 
    def stop(self):
        self._timer.stop()
 
    def _tick(self):
        self._idx = (self._idx + 1) % len(self._steps)
        self._set(self._steps[self._idx])

# ---------------------------------------------------------------------------
# Metrics panel
# ---------------------------------------------------------------------------

class MetricsPanelWidget(QWidget):
    """Shows token/cost/tool metrics for the active conversation."""

    qa_toggled = Signal(bool)
    vision_toggled = Signal(bool)
    pipeline_toggled = Signal(bool)
    engagement_toggled = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._build_ui()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(4)

        header = QLabel("<b>Conversation Metrics</b>")
        header.setAlignment(Qt.AlignCenter)
        root.addWidget(header)

        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setFrameShadow(QFrame.Sunken)
        root.addWidget(sep)

        tok_box = QGroupBox("Tokens")
        tok_layout = QVBoxLayout(tok_box)
        tok_layout.setSpacing(2)
        self._lbl_in    = QLabel()
        self._lbl_out   = QLabel()
        self._lbl_total = QLabel()
        for lbl in (self._lbl_in, self._lbl_out, self._lbl_total):
            lbl.setTextFormat(Qt.RichText)
            tok_layout.addWidget(lbl)
        root.addWidget(tok_box)

        perf_box = QGroupBox("Performance")
        perf_layout = QVBoxLayout(perf_box)
        perf_layout.setSpacing(2)
        self._lbl_time = QLabel()
        self._lbl_cost = QLabel()
        for lbl in (self._lbl_time, self._lbl_cost):
            lbl.setTextFormat(Qt.RichText)
            perf_layout.addWidget(lbl)
        root.addWidget(perf_box)

        tool_box = QGroupBox("Tool Calls")
        tool_layout = QVBoxLayout(tool_box)
        tool_layout.setSpacing(2)
        self._lbl_calls  = QLabel()
        self._lbl_failed = QLabel()
        self._lbl_soft   = QLabel()
        for lbl in (self._lbl_calls, self._lbl_failed, self._lbl_soft):
            lbl.setTextFormat(Qt.RichText)
            tool_layout.addWidget(lbl)
        root.addWidget(tool_box)

        self._btn_save = QPushButton("Save Usage Report")
        self._btn_save.setStyleSheet(
            "padding: 4px; background-color: #2980b9; "
            "color: white; border-radius: 3px; font-size: 11px;"
        )
        root.addWidget(self._btn_save)

        self._btn_report = QPushButton("Report Issue")
        self._btn_report.setStyleSheet(
            "padding: 4px; background-color: #e74c3c; "
            "color: white; border-radius: 3px; font-size: 11px;"
        )
        root.addWidget(self._btn_report)

        self._btn_pipeline = QPushButton("Run Pipeline")
        self._btn_pipeline.setStyleSheet(
            "QPushButton { padding: 4px; background-color: #27ae60; "
            "color: white; border-radius: 3px; font-size: 11px; } "
            "QPushButton:disabled { background-color: #d5d8dc; color: #8a8f94; }"
        )
        self._btn_pipeline.setEnabled(False)     # until this chat has exported a pipeline
        root.addWidget(self._btn_pipeline)

        sep2 = QFrame()
        sep2.setFrameShape(QFrame.HLine)
        sep2.setFrameShadow(QFrame.Sunken)
        root.addWidget(sep2)

        agent_box = QGroupBox("Agent Options")
        agent_layout = QVBoxLayout(agent_box)
        agent_layout.setSpacing(4)
        self._qa_checkbox = QCheckBox("QA Agent")
        self._qa_checkbox.setChecked(False)
        self._qa_checkbox.stateChanged.connect(
            lambda _: self.qa_toggled.emit(self._qa_checkbox.isChecked())
        )
        agent_layout.addWidget(self._qa_checkbox)

        qa_desc = QLabel(
            "Audits the finished project against publication-readiness "
            "checks and writes <i>QA_Checklist_Report.md</i>.<br>"
            "<span style='color:#c0392b;'>Expensive — adds significant "
            "token cost per workflow.</span>"
        )
        qa_desc.setTextFormat(Qt.RichText)
        qa_desc.setWordWrap(True)
        qa_desc.setStyleSheet("color:#555; font-size:10px; padding-left:18px;")
        agent_layout.addWidget(qa_desc)

        self._vision_checkbox = QCheckBox("Vision Judge")
        self._vision_checkbox.setChecked(False)
        self._vision_checkbox.stateChanged.connect(
            lambda _: self.vision_toggled.emit(self._vision_checkbox.isChecked())
        )
        agent_layout.addWidget(self._vision_checkbox)

        vision_desc = QLabel(
            "Reviews a representative input and every image-producing step.<br>"
            "<span style='color:#c0392b;'>Adds API calls and token cost.</span>"
        )
        vision_desc.setTextFormat(Qt.RichText)
        vision_desc.setWordWrap(True)
        vision_desc.setStyleSheet("color:#555; font-size:10px; padding-left:18px;")
        agent_layout.addWidget(vision_desc)

        self._pipeline_checkbox = QCheckBox("Automatic pipeline compilation")
        self._pipeline_checkbox.setChecked(True)
        self._pipeline_checkbox.stateChanged.connect(
            lambda _: self.pipeline_toggled.emit(self._pipeline_checkbox.isChecked())
        )
        agent_layout.addWidget(self._pipeline_checkbox)

        pipeline_desc = QLabel(
            "Saves the finished analysis as a one-click pipeline for "
            "<i>Run Pipeline</i>, test-running it once.<br>"
            "<span style='color:#c0392b;'>Heavier pipelines take more time — the "
            "test run repeats every step.</span>"
        )
        pipeline_desc.setTextFormat(Qt.RichText)
        pipeline_desc.setWordWrap(True)
        pipeline_desc.setStyleSheet("color:#555; font-size:10px; padding-left:18px;")
        agent_layout.addWidget(pipeline_desc)

        self._engagement_checkbox = QCheckBox("Engagement during script mode")
        self._engagement_checkbox.setChecked(not _is_unattended_mode())
        self._engagement_checkbox.stateChanged.connect(
            lambda _: self.engagement_toggled.emit(self._engagement_checkbox.isChecked())
        )
        agent_layout.addWidget(self._engagement_checkbox)

        engagement_desc = QLabel(
            "Fiji scripts may ask you in a dialog, e.g. to choose a setting or draw a "
            "region. <span style='color:#c0392b;'>Turn off when you are away </span>"
        )
        engagement_desc.setTextFormat(Qt.RichText)
        engagement_desc.setWordWrap(True)
        engagement_desc.setStyleSheet("color:#555; font-size:10px; padding-left:18px;")
        agent_layout.addWidget(engagement_desc)
        root.addWidget(agent_box)

        root.addStretch()

        self.update_metrics({
            "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
            "thinking_seconds": 0.0, "cost_usd": 0.0,
            "tool_calls": 0, "failed_tool_calls": 0, "soft_error_tool_calls": 0,
        })

    @staticmethod
    def _fmt(name: str, value: str, color: str, bold: bool = False) -> str:
        w = "bold" if bold else "normal"
        return (
            f"<span style='color:#555;'>{name}:</span> "
            f"<span style='color:{color};font-weight:{w};'>{value}</span>"
        )

    @Slot(dict)
    def update_metrics(self, data: dict):
        f = self._fmt
        self._lbl_in.setText(    f("Input",   f"{data['input_tokens']:,}",  "#2980b9"))
        self._lbl_out.setText(   f("Output",  f"{data['output_tokens']:,}", "#27ae60"))
        self._lbl_total.setText( f("Total",   f"{data['total_tokens']:,}",  "#8e44ad", bold=True))

        secs  = data["thinking_seconds"]
        t_str = f"{int(secs//60)}m {int(secs%60)}s" if secs >= 60 else f"{secs:.1f}s"
        self._lbl_time.setText(  f("Think time", t_str,    "#16a085"))

        cost     = data["cost_usd"]
        cost_str = f"${cost:.4f}" if cost >= 0.0001 else "-"
        self._lbl_cost.setText(  f("Est. cost",  cost_str, "#c0392b", bold=True))

        self._lbl_calls.setText( f("Total",       str(data["tool_calls"]),            "#2c3e50"))
        self._lbl_failed.setText(f("Hard errors", str(data["failed_tool_calls"]),     "#e74c3c"))
        self._lbl_soft.setText(  f("Soft errors", str(data["soft_error_tool_calls"]), "#e67e22"))

# ---------------------------------------------------------------------------
# Report-issue dialog
# ---------------------------------------------------------------------------

_ISSUES_URL = "https://github.com/MMV-Lab/Agentic-J/issues/new"
_REPORT_EMAIL = "agentj.help@gmail.com"


class FeedbackDialog(QDialog):
    """Points the user to GitHub issues or the support email address.

    There is no browser inside the container, so both are shown as selectable
    text with a Copy button; a copy lands in the noVNC clipboard panel.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Report Issue")
        self.setMinimumWidth(480)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(14, 14, 14, 14)

        intro = QLabel(
            "<b>Found a problem or have a suggestion?</b><br>"
            "<span style='color:#555; font-size:11px;'>"
            "Open an issue on GitHub (needs a GitHub account) or email us. "
            "Please describe what you asked the agent to do and what went wrong.</span>"
        )
        intro.setTextFormat(Qt.RichText)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        layout.addWidget(self._copy_row("GitHub issue", _ISSUES_URL))
        layout.addWidget(self._copy_row("Email", _REPORT_EMAIL))

        hint = QLabel(
            "<span style='color:#888; font-size:10px;'>"
            "Copied text appears in the clipboard panel of the noVNC side bar, "
            "from where you can paste it into your own browser or email program.</span>"
        )
        hint.setTextFormat(Qt.RichText)
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self._status = QLabel("")
        self._status.setStyleSheet("color:#27ae60; font-size:11px;")
        layout.addWidget(self._status)

        btn_box = QDialogButtonBox(QDialogButtonBox.Close)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    def _copy_row(self, label: str, text: str) -> QGroupBox:
        box = QGroupBox(label)
        row = QHBoxLayout(box)
        value = QLabel(text)
        value.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(value, 1)
        btn = QPushButton("Copy")
        btn.setFixedWidth(70)
        btn.clicked.connect(lambda: self._copy(label, text))
        row.addWidget(btn)
        return box

    def _copy(self, label: str, text: str) -> None:
        QApplication.clipboard().setText(text)
        self._status.setText(f"{label} copied.")


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

class AgentWorker(QObject):
    event_received = Signal(dict)
    finished = Signal()
    error = Signal(str)
    # (scripts signalled, scripts that ignored the stop) — lets the UI tell the
    # user the truth when a Groovy script cannot actually be killed.
    stop_report = Signal(int, int)
    # Watchdog verdicts, surfaced in the chat rather than buried in the log.
    watchdog_notice = Signal(str)
    note_delivered  = Signal(str)
    detached_done   = Signal(str, str)      # (label, result-as-prompt)
    detached_started = Signal(str)          # (label) — handed back, still running
    # Emitted when a prompt is actually DEQUEUED, whoever queued it. The GUI marks
    # itself busy from here, because a turn can start without the user pressing Send:
    # a detached script's result and re-queued notes both arrive through the queue.
    turn_started = Signal(str)
    # Notes the user posted after the agent's final model turn; re-submitted as a
    # prompt rather than silently dropped. Carries how many.
    notes_requeued = Signal(int)

    def __init__(self, supervisor, thread_id: str, tracker_callback):
        super().__init__()
        self.supervisor       = supervisor
        self.thread_id        = thread_id
        self.tracker_callback = tracker_callback
        self.tasks            = Queue()
        self._stop_requested  = False

    @Slot()
    def start(self):
        if jpype.isJVMStarted() and not jpype.isThreadAttachedToJVM():
            jpype.attachThreadToJVM()
        while True:
            prompt = self.tasks.get()
            if prompt is None:
                break
            self._stop_requested = False
            stop_signal.clear()
            self.turn_started.emit(prompt)
            self._run_prompt(prompt)

    def _run_prompt(self, user_input: str):
        # The agent watchdog counts consecutive turns where the user rejects a
        # segmentation, and past its limit tells the agent to switch to fine-tuning.
        # It is done HERE because this is the only place every mode passes through:
        # the ledger-context route it used before needs a project workspace, which a
        # quick job in fast mode may never create.
        content = user_input
        try:
            from imagentj.agent_watchdog import note_prompt, pending_directive
            note_prompt(user_input)
            directive = pending_directive()
            if directive:
                content = f"{directive}\n\n---\n\n{user_input}"
        except Exception:
            pass                     # monitoring must never break the send path
        try:
            # InterjectMiddleware has no way to learn which chat is running —
            # Runtime carries no config — so tell it explicitly, here, on the
            # thread that is about to run the graph.
            interject.bind_thread(self.thread_id)
            config = {
                "configurable": {"thread_id": self.thread_id},
                "callbacks":    [self.tracker_callback],
            }
            gen = self.supervisor.stream(
                {"messages": [{"role": "user", "content": content}]},
                config=config,
                stream_mode="updates",
            )
            for event in gen:
                if self._stop_requested:
                    gen.close()
                    break
                self.event_received.emit(event)
        except Exception as e:
            log.exception(f"_run_prompt exception: {e}")
            if is_bio_refusal(e):
                # A provider biological-risk refusal has already been retried
                # with reasoning state stripped (and sensitive terms neutralised)
                # downstream. Reaching here means every reformulation was refused;
                # say so explicitly instead of reporting a generic "unhandled
                # agent error" that loses why the run actually stopped.
                self.error.emit(
                    "Provider flagged this task as a possible biological-risk prompt. "
                    "The request was reformulated (injected skill catalogue and "
                    "reasoning state removed, then pathogen names neutralised) and "
                    "retried; every formulation was refused. No further automatic "
                    "retry is safe — rephrase the task description upstream if you "
                    "want to try again. Details: " + str(e)
                )
            else:
                self.error.emit(str(e))
        finally:
            log.debug("_run_prompt finished")
            # A note posted after the agent's last model turn would otherwise sit
            # in the queue for ever, looking delivered to the user but seen by
            # nobody. Re-submit it as an ordinary prompt so the run continues.
            stranded = interject.drain(self.thread_id)
            if stranded and not self._stop_requested:
                log.info("re-submitting %d undelivered note(s) as a prompt", len(stranded))
                self.notes_requeued.emit(len(stranded))
                self.tasks.put("\n\n".join(stranded))
            self.finished.emit()

    def submit(self, prompt: str):
        self.tasks.put(prompt)

    def request_stop(self):
        self._stop_requested = True
        stop_signal.request_stop()

        # Terminate whatever code is executing right now. Python subprocesses die
        # outright (whole process group); an in-JVM Groovy script can only be asked
        # to abort, so report back which ones actually stopped rather than assuming.
        handles = run_control.terminate_all("Stopped by user", by="user")
        if not handles:
            return
        stubborn = [h for h in handles if h.terminate_succeeded is False]
        log.info(
            f"Stop: signalled {len(handles)} running script(s), "
            f"{len(stubborn)} did not stop"
        )
        self.stop_report.emit(len(handles), len(stubborn))


# ---------------------------------------------------------------------------
# Chat history sidebar
# ---------------------------------------------------------------------------

class ChatHistoryPanel(QWidget):
    thread_selected    = Signal(str)
    new_chat_requested = Signal()

    def __init__(self):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        self.setMinimumWidth(180)
        self.setMaximumWidth(280)

        layout = QVBoxLayout()
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        header = QLabel("<b>Chat history</b>")
        header.setStyleSheet("font-size: 13px; padding: 4px 0;")
        layout.addWidget(header)

        self.btn_new = QPushButton("New Chat")
        # The :disabled rule is the point. A stylesheet with a fixed background
        # overrides Qt's disabled palette, so without it the button still looks
        # bright green and clickable while the panel is disabled — it swallows the
        # click and appears broken, rather than reading as unavailable. The panel is
        # disabled whenever anything is running, including a detached script.
        self.btn_new.setStyleSheet(
            "QPushButton { background-color: #2ecc71; color: white; font-weight: bold; "
            "padding: 6px; border-radius: 4px; }"
            "QPushButton:disabled { background-color: #cfd8dc; color: #8f9ba1; }"
        )
        self.btn_new.setToolTip("Disabled while a task is running in this chat")
        self.btn_new.clicked.connect(self.new_chat_requested)
        layout.addWidget(self.btn_new)

        self.session_list = QListWidget()
        self.session_list.setWordWrap(True)
        self.session_list.setStyleSheet(
            "QListWidget { border: 1px solid #ddd; border-radius: 4px; outline: none; }"
            "QListWidget::item { padding: 6px 4px; border-bottom: 1px solid #eee; }"
            "QListWidget::item:selected, "
            "QListWidget::item:selected:active, "
            "QListWidget::item:selected:!active { background-color: #3498db; color: white; }"
            "QListWidget::item:hover:!selected { background-color: #e8f4fd; }"
            # Same reason as the button: make "you cannot switch chats right now"
            # visible rather than only enforced.
            "QListWidget:disabled { background-color: #f4f6f7; color: #9aa4aa; }"
        )
        self.session_list.itemClicked.connect(self._on_item_clicked)
        layout.addWidget(self.session_list)

        self.setLayout(layout)
        self._thread_ids: list[str] = []

    def populate(self, threads: list[tuple[str, dict]]):
        self.session_list.clear()
        self._thread_ids = []
        for thread_id, meta in threads:
            title    = meta.get("title", "Untitled")
            date_str = meta.get("last_updated", "")[:10]
            item = QListWidgetItem(f"{title}\n{date_str}")
            item.setSizeHint(QSize(0, 52))
            self.session_list.addItem(item)
            self._thread_ids.append(thread_id)

    def set_active(self, thread_id: str):
        if thread_id in self._thread_ids:
            self.session_list.setCurrentRow(self._thread_ids.index(thread_id))
        else:
            self.session_list.clearSelection()

    def _on_item_clicked(self, item: QListWidgetItem):
        idx = self.session_list.row(item)
        if 0 <= idx < len(self._thread_ids):
            self.thread_selected.emit(self._thread_ids[idx])


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class ImageJAgentGUI(QWidget):
    start_agent_work = Signal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Agentic-J - AI Supervisor & Script Library")
        self.resize(1100, 680)
        self.setAcceptDrops(True)
        self.attached_files: list[str] = []
        self._engagement_locked = False      # fixed for this chat once planning began

        self.history_manager = ChatHistoryManager()

        # Streaming state
        self._current_ai_bubble: MessageBubble | None = None
        self._ai_response_buffer: str = ""
        self._status_bubble: MessageBubble | None = None
        self._agent_had_error: bool = False

        # Agent + tracker (init_agent returns 5 values)
        (self.supervisor,
         self.checkpointer,
         self._metrics,
         self._metrics_bridge,
         self._tracker_cb) = init_agent()

        # --- Main layout ---
        main_layout = QHBoxLayout()
        splitter    = QSplitter(Qt.Horizontal)

        # LEFT: chat history sidebar
        self.history_panel = ChatHistoryPanel()
        self.history_panel.thread_selected.connect(self.switch_thread)
        self.history_panel.new_chat_requested.connect(self.new_chat)

        # MIDDLE: chat interface
        chat_widget = QWidget()
        chat_layout = QVBoxLayout()

        self.chat_scroll = ChatScrollArea()

        self.input_line = QTextEdit()
        self.input_line.setFixedHeight(120)

        self.send_button = QPushButton("Send")
        self.send_button.setStyleSheet(
            "background-color: #3498db; color: white; font-weight: bold; padding: 8px; border:none;"
        )

        self.stop_button = QPushButton("Stop")
        self.stop_button.setEnabled(False)
        self.stop_button.setStyleSheet(
            "background-color: #bdc3c7; color: #7f8c8d; font-weight: bold; padding: 8px; border:none;"
        )
        self.stop_button.clicked.connect(self.on_stop)

        self.status_label = QLabel("Agent is ready to help")
        self.status_label.setStyleSheet("color: green; font-weight: bold;")
        # Ignored horizontally: the label may report any width it likes and the layout
        # will not grow to fit it, so appending the process name cannot resize the chat.
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._base_status = "Ready"
        # Ticks the elapsed time of any detached run. One second, and it only ever
        # rewrites a label, so it costs nothing when nothing is running.
        self._bg_ticker = QTimer(self)
        self._bg_ticker.timeout.connect(self._render_status)
        self._bg_ticker.start(1000)

        btn_row = QHBoxLayout()
        btn_row.addWidget(self.send_button, stretch=4)
        btn_row.addWidget(self.stop_button, stretch=1)

        chat_layout.addWidget(self.chat_scroll,        stretch=3)
        chat_layout.addWidget(self.input_line,         stretch=1)
        chat_layout.addLayout(btn_row)
        chat_layout.addWidget(self.status_label,       stretch=0)
        chat_widget.setLayout(chat_layout)

        # RIGHT: metrics panel
        self.metrics_panel = MetricsPanelWidget()
        self.metrics_panel.setMinimumWidth(190)
        self.metrics_panel.setMaximumWidth(250)
        self.metrics_panel._btn_save.clicked.connect(self._save_report)
        self.metrics_panel._btn_report.clicked.connect(self._open_feedback_dialog)
        self.metrics_panel._btn_pipeline.clicked.connect(self._run_pipeline)
        self.metrics_panel.qa_toggled.connect(self._on_qa_toggled)
        self.metrics_panel.vision_toggled.connect(self._on_vision_toggled)
        self.metrics_panel.pipeline_toggled.connect(self._on_pipeline_toggled)
        self.metrics_panel.engagement_toggled.connect(self._on_engagement_toggled)

        splitter.addWidget(self.history_panel)
        splitter.addWidget(chat_widget)
        splitter.addWidget(self.metrics_panel)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)

        main_layout.addWidget(splitter)
        self.setLayout(main_layout)

        # Wire signals
        self.send_button.clicked.connect(self.on_send)
        self.input_line.installEventFilter(self)
        self._metrics_bridge.updated.connect(self.metrics_panel.update_metrics)

        # Initialize ImageJ
        self.ij = get_ij()
        self.ij.ui().showUI()

        # Worker thread
        self.current_thread_id: str = ""
        self._is_new_thread: bool   = True

        self.thread = QThread()
        self.worker = AgentWorker(self.supervisor, "", self._tracker_cb)
        self.worker.moveToThread(self.thread)

        self.thread.started.connect(self.worker.start)
        self.worker.event_received.connect(self.handle_event)
        self.worker.finished.connect(self.on_agent_finished)
        self.worker.error.connect(self.on_agent_error)
        self.worker.stop_report.connect(self.on_stop_report)
        self.worker.watchdog_notice.connect(self.on_watchdog_notice)
        self.worker.note_delivered.connect(self.on_note_delivered)
        self.worker.detached_done.connect(self.on_detached_done)
        self.worker.detached_started.connect(self.on_detached_started)
        self.worker.turn_started.connect(self.on_turn_started)
        self.worker.notes_requeued.connect(self.on_notes_requeued)
        # The watchdog fires from its own thread; hop onto the GUI thread via the
        # worker's signal rather than touching widgets directly.
        watchdog.set_notifier(self.worker.watchdog_notice.emit)
        # Same cross-thread route: the middleware drains notes on the agent worker
        # thread, and only the GUI thread may touch widgets. Its own signal, not
        # watchdog_notice — that slot sets the status to "Watchdog intervened".
        interject.set_notifier(self.worker.note_delivered.emit)
        # A detached script finishes on its own worker thread. Hand the result back
        # through a signal so it is submitted on the GUI thread like any other prompt.
        detached.set_completion_notifier(self.worker.detached_done.emit)
        detached.set_detach_notifier(self.worker.detached_started.emit)
        self.thread.start()

        self._current_status_bubble = None
        self._active_tasks = {} # Tracks tool_id -> status_text

        self._init_session()

        if is_benchmark_mode():       
            setup_benchmark_gui(self)

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    def _init_session(self):
        threads = self.history_manager.list_threads()
        self.history_panel.populate(threads)
        if threads:
            self._load_thread(threads[0][0])
        else:
            self._start_new_thread()

    def _start_new_thread(self):
        thread_id = self.history_manager.create_thread()
        self.current_thread_id = thread_id
        self.worker.thread_id  = thread_id
        self._is_new_thread    = True
        self._current_ai_bubble   = None
        self._ai_response_buffer  = ""
        self._status_bubble       = None
        self._tracker_cb.switch_thread(thread_id)

        self.chat_scroll.clear_messages()
        self.chat_scroll.add_message('ai', intro_message)
        self._set_vision_checkbox(False)
        self._set_pipeline_project("")
        self._engagement_locked = False
        self._sync_controls()

        self.history_panel.populate(self.history_manager.list_threads())
        self.history_panel.set_active(thread_id)

        if is_benchmark_mode():      
            setup_benchmark_gui(self)

    def _load_thread(self, thread_id: str):
        self.current_thread_id = thread_id
        self.worker.thread_id  = thread_id
        self._is_new_thread    = False
        self._current_ai_bubble  = None
        self._ai_response_buffer = ""
        self._status_bubble      = None
        self._tracker_cb.switch_thread(thread_id)

        self.chat_scroll.clear_messages()

        state_values = self.history_manager.get_state_values(self.supervisor, thread_id)
        messages = state_values.get("messages", [])
        self._set_vision_checkbox(bool(state_values.get("vision_enabled", False)))
        if not messages:
            self.chat_scroll.add_message('ai', intro_message)
        else:
            for msg in messages:
                msg_type   = getattr(msg, 'type', '') or ''
                content    = _extract_text(getattr(msg, 'content', ''))
                tool_calls = getattr(msg, 'tool_calls', None) or []

                if msg_type == 'human' and content:
                    for role, text in _history_bubbles(content):
                        self.chat_scroll.add_message(role, text, auto_scroll=False)
                elif msg_type == 'ai' and content and not tool_calls:
                    self.chat_scroll.add_message('ai', content, auto_scroll=False)

            # Scroll to the last bubble once all messages are laid out
            self.chat_scroll.scroll_to_bottom()

        exported = [tc.get("args", {}).get("project_root", "") for msg in messages
                    for tc in (getattr(msg, "tool_calls", None) or [])
                    if isinstance(tc, dict) and tc.get("name") == "export_pipeline"]
        self._set_pipeline_project(exported[-1] if exported else "")

        # chats from before the option count as engaged, which is how they ran
        self._engagement_locked = any(
            _starts_planning(tc.get("name", ""), tc.get("args", {}))
            for msg in messages for tc in (getattr(msg, "tool_calls", None) or [])
            if isinstance(tc, dict))
        if self._engagement_locked:
            self._apply_engagement(
                self.history_manager.get_setting(thread_id, "engagement", True))
        self._sync_controls()

        self.history_panel.set_active(thread_id)

    # ------------------------------------------------------------------
    # History panel slots
    # ------------------------------------------------------------------

    def new_chat(self):
        if self._anything_running():
            QMessageBox.warning(
                self, "Still running",
                "A task is still running in this chat — its result will arrive here "
                "when it finishes.\n\nStarting or switching chats now would deliver "
                "it into the wrong conversation. Wait for it, or press Stop."
            )
            return
        self._start_new_thread()

    def switch_thread(self, thread_id: str):
        if thread_id == self.current_thread_id:
            return
        if self._anything_running():
            QMessageBox.warning(
                self, "Still running",
                "A task is still running in this chat — its result will arrive here "
                "when it finishes.\n\nStarting or switching chats now would deliver "
                "it into the wrong conversation. Wait for it, or press Stop."
            )
            return
        self._load_thread(thread_id)

    # ------------------------------------------------------------------
    # One-click pipeline (imagentj.pipeline_runner) — no agent involved
    # ------------------------------------------------------------------

    _pipeline_project = ""        # the project this chat exported a pipeline for
    _pipeline_proc = None

    def _set_pipeline_project(self, project: str):
        """The button is live only when THIS chat exported a pipeline and it is on disk."""
        self._pipeline_project = project or ""
        ready = bool(project) and os.path.isfile(os.path.join(project, "pipeline.json"))
        button = self.metrics_panel._btn_pipeline
        button.setEnabled(ready and self._pipeline_proc is None)
        button.setToolTip(
            f"Re-run the pipeline of {os.path.basename(project.rstrip('/'))} without the agent"
            if ready else "Available once the agent has exported a pipeline in this chat")

    @staticmethod
    def _input_tag(step: dict) -> str:
        """How a step involves the user: a reused result of their handwork is a human step;
        a step that replays what they answered runs on its own but carries their input."""
        # manifests from before the flag: a replay record or the old "human" mode
        if not (step.get("human_input", bool(step.get("replay"))) or step.get("mode") == "human"):
            return ""
        return "[HUMAN STEP]" if step.get("mode") in ("frozen", "human") else "[USES YOUR ANSWERS]"

    @staticmethod
    def _pipeline_overview(manifest: dict, out: str) -> tuple:
        """(summary, full output list) shown before a run."""
        reused = " — reused from the original run, not repeated"
        lines = ([manifest["summary"], ""] if manifest.get("summary") else []) + ["Steps, in order:"]
        for number, step in enumerate(manifest["steps"], 1):
            where = "Fiji" if step["script"].endswith(".groovy") else "Python"
            tag = ImageJAgentGUI._input_tag(step)
            lines.append(f"  {number}. {tag + ' ' if tag else ''}"
                         f"{step.get('does') or step['name']}  [{where}]"
                         f"{reused if step.get('mode') in ('frozen', 'human') else ''}")
            # what the user supplied when the agent ran it, played back in this run
            lines += [f"       – {line}" for line in step.get("replay_summary") or []]
        lines += ["", "Runs on the original data.",
                  f"Output folder: {out}", "Earlier results are kept; nothing is overwritten."]
        outputs = manifest.get("outputs") or []
        if outputs:
            folders = {}
            for rel in outputs:
                folders[os.path.dirname(rel) or "."] = folders.get(os.path.dirname(rel) or ".", 0) + 1
            lines += ["", f"It will produce {len(outputs)} files:"]
            lines += [f"  {folder}/  ({count})" for folder, count in sorted(folders.items())]
        if not manifest.get("verified"):
            lines += ["", "WARNING: this pipeline was never test-run successfully; it may "
                          "stop part-way or be incomplete."]
        return "\n".join(lines), "\n".join(outputs)

    @staticmethod
    def _pipeline_export_message(manifest: dict, project: str) -> tuple:
        """(role, text) of the bubble posted when the agent has exported a pipeline:
        the steps in plain words and, separately, where a person's input is part of it."""
        steps = manifest.get("steps", [])
        lines = [f"**Pipeline saved** for `{os.path.basename(project.rstrip('/'))}` — "
                 f"{len(steps)} step{'s' if len(steps) != 1 else ''}.", ""]
        human = []
        for number, step in enumerate(steps, 1):
            tag = ImageJAgentGUI._input_tag(step)
            reused = step.get("mode") in ("frozen", "human")
            lines.append(f"{number}. {f'**{tag}** ' if tag else ''}"
                         f"{step.get('does') or step['name']}"
                         + (" *(reused from the original run, not repeated)*" if reused else ""))
            if tag:
                human.append((number, reused, step.get("replay_summary") or []))
        lines.append("")
        if human:
            lines.append("**Your input in this pipeline:**")
            for number, reused, details in human:
                lines.append(f"- Step {number}: " + ("its saved result is reused" if reused
                                                     else "replayed as you gave it"))
                lines += [f"  - {detail}" for detail in details]
        else:
            lines.append("No step needed your input.")
        lines += ["", "Press **Run Pipeline** to repeat it on the original data without the agent."]
        return "pipeline", "\n".join(lines)

    @staticmethod
    def _pipeline_finish_message(code: int, headlines: list, manifest: dict, out: str,
                                 stopped: bool = False) -> tuple:
        """(role, text) of the bubble that closes a run. The step headlines above it are
        grey system lines, easy to miss; this is the part the user actually reads."""
        if stopped:
            step = next((h.split(":", 1)[0] for h in reversed(headlines) if h.startswith("[")), "")
            text = ("**Pipeline stopped** — you ended the run with Stop"
                    + (f" during step {step}" if step else "") + ". Results written so far "
                    f"are in `{out}`; they are incomplete.")
            return "pipeline", text
        if code:
            failed = next((h for h in reversed(headlines) if "FAILED" in h or "ERROR" in h),
                          f"the runner exited with code {code}")
            log_line = next((h for h in reversed(headlines) if h.startswith("Pipeline stopped")), "")
            text = f"**Pipeline stopped.** {failed}"
            if log_line:
                text += f"\n\nLog: `{log_line.split('Log:', 1)[-1].strip()}`"
            return "error", text

        text = "**Pipeline finished.**"
        made = [rel for rel in manifest.get("outputs") or []
                if os.path.exists(os.path.join(out, rel))]
        if made:
            shown = "\n".join(f"- `{rel}`" for rel in made[:15])
            more = f"\n- … and {len(made) - 15} more" if len(made) > 15 else ""
            text += f"\n\nResults:\n{shown}{more}"
        text += f"\n\nFolder: `{out}`"
        return "pipeline", text

    def _run_pipeline(self):
        from PySide6.QtCore import QProcess
        project = self._pipeline_project
        try:
            with open(os.path.join(project, "pipeline.json"), encoding="utf-8") as handle:
                manifest = json.load(handle)
        except (OSError, ValueError):
            self._set_pipeline_project("")
            return
        out = os.path.join(project, "pipeline_runs", time.strftime("%Y%m%d_%H%M%S"))
        args = ["-m", "imagentj.pipeline_runner", project, "--out", out]

        summary, outputs = self._pipeline_overview(manifest, out)
        box = QMessageBox(QMessageBox.Information,
                          f"Pipeline of {os.path.basename(project.rstrip('/'))}", summary)
        if outputs:
            box.setDetailedText(outputs)
        agree = box.addButton("Agree and run", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.exec()
        if box.clickedButton() is not agree:
            return

        from PySide6.QtCore import QProcessEnvironment
        from imagentj.tools.script_tools import _batch_env
        from imagentj.pipeline_runner import PROGRESS
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        env = QProcessEnvironment.systemEnvironment()
        # this app's own Fiji is running: give the pipeline the batch-sized heap
        env.insert("IMAGENTJ_BATCH_HEAP", _batch_env()["IMAGENTJ_JVM_HEAP"])
        env.insert("IMAGENTJ_PIPELINE_GROUP", "1")     # its own process group, for Stop
        proc.setProcessEnvironment(env)
        headlines = []
        thread_id = self.current_thread_id
        self._pipeline_stop_requested = False

        def _read():
            for line in bytes(proc.readAllStandardOutput()).decode(errors="replace").splitlines():
                # step headlines and the final verdict; script chatter stays in run.log
                if PROGRESS.match(line):
                    headlines.append(line)
                    self.chat_scroll.add_message("system", line)

        def _done(code, status):
            _read()
            self._pipeline_proc = None
            pipeline_status.finished()
            self._render_status()                    # status line, Stop and chat list
            self._set_pipeline_project(self._pipeline_project)   # this chat may have none
            # Stop's SIGTERM makes the runner exit 143, but a SIGKILL'd one reports code 0
            # with CrashExit — so the flag decides, not the code
            stopped = self._pipeline_stop_requested or status == QProcess.CrashExit
            # A stopped run's folder is kept (its log shows how far it got) but renamed,
            # so it cannot be mistaken for a finished run when browsing pipeline_runs/
            nonlocal out
            if stopped and os.path.isdir(out) and not os.path.exists(out + "_stopped"):
                try:
                    os.rename(out, out + "_stopped")
                    out += "_stopped"
                except OSError:
                    log.exception("could not mark the stopped run folder %s", out)
            if self.current_thread_id == thread_id:  # the user may have moved to another chat
                self.chat_scroll.add_message(
                    *self._pipeline_finish_message(code, headlines, manifest, out, stopped))
            self._note_to_agent(thread_id, (
                "[Automatic note — no reply needed] The user's re-run of this project's "
                "exported pipeline (Run Pipeline button, without the agent, original data) "
                + ("was STOPPED by the user." if stopped else
                   f"FAILED: {next((h for h in reversed(headlines) if 'FAILED' in h or 'ERROR' in h), f'exit code {code}')}."
                   if code else "finished successfully.")
                + f" Fiji scripts can run again. Outputs and logs: {out}"))

        proc.readyReadStandardOutput.connect(_read)
        proc.finished.connect(_done)
        self._pipeline_proc = proc
        pipeline_status.started(project)
        self.metrics_panel._btn_pipeline.setEnabled(False)
        self.chat_scroll.add_message("system", f"Running pipeline of {os.path.basename(project)} …")
        proc.start(sys.executable, args)
        self._render_status()
        self._note_to_agent(thread_id, (
            "[Automatic note — no reply needed] The user started a re-run of this project's "
            f"exported pipeline (Run Pipeline button; outputs go to {out}). Until it ends, "
            "Fiji scripts and export_pipeline will not start; answering questions and "
            "Python scripts are fine. A note arrives here when it ends."))

    def _announce_pipeline_export(self, project: str, tool_result: str):
        """Show the user what was just exported, without relying on the agent to say it."""
        path = os.path.join(project or "", "pipeline.json")
        try:
            # a refused export leaves an older manifest in place: only a fresh one counts
            first_line = (tool_result.strip().splitlines() or [""])[0]
            if "ERROR" in first_line or time.time() - os.path.getmtime(path) > 300:
                return
            with open(path, encoding="utf-8") as handle:
                manifest = json.load(handle)
            self._current_ai_bubble = None       # the agent's next text starts its own bubble
            self.chat_scroll.add_message(*self._pipeline_export_message(manifest, project))
        except Exception:
            log.exception("could not show the exported pipeline in the chat")

    def _note_to_agent(self, thread_id: str, note: str):
        """Put `note` in the chat's history without spending a turn: the agent reads it
        with the user's next message (or at its next step, when it is mid-turn)."""
        try:
            from langchain_core.messages import HumanMessage
            if self._agent_is_busy():
                interject.post(thread_id, note)
                return
            self.supervisor.update_state({"configurable": {"thread_id": thread_id}},
                                         {"messages": [HumanMessage(content=note)]})
        except Exception:
            log.exception("could not record the pipeline run in the chat")

    def _stop_pipeline(self):
        """End the pipeline run with everything it started: the runner leads its own
        process group (IMAGENTJ_PIPELINE_GROUP), so the Fiji and Python processes of
        the current step go down with it. SIGTERM first — the runner then waits up to
        5 s for its step to exit — and SIGKILL if anything is still there after 8 s."""
        import signal
        proc = self._pipeline_proc
        if proc is None:
            return
        self._pipeline_stop_requested = True
        pid = int(proc.processId())

        def _signal(sig):
            try:
                os.killpg(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        _signal(signal.SIGTERM)
        QTimer.singleShot(8000, lambda: self._pipeline_proc is proc and _signal(signal.SIGKILL))

    # ------------------------------------------------------------------
    # Report export
    # ------------------------------------------------------------------

    def _save_report(self):
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Usage Report",
            os.path.expanduser("~/agentic-j_usage_report.json"),
            "JSON files (*.json);;All files (*)",
        )
        if not path:
            return
        try:
            report = self._tracker_cb.get_report()
            with open(path, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2, ensure_ascii=False)
            QMessageBox.information(self, "Saved", f"Report saved to:\n{path}")
        except Exception as e:
            log.exception(f"Failed to save report: {e}")
            QMessageBox.warning(self, "Save Failed", str(e))


    def _open_feedback_dialog(self):
        dlg = FeedbackDialog(parent=self)
        dlg.exec()

    # ------------------------------------------------------------------
    # Status / UI helpers
    # ------------------------------------------------------------------

    def eventFilter(self, obj, event):
        if obj == self.input_line and event.type() == QEvent.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() == Qt.KeyboardModifier.NoModifier:
                    self.on_send()
                    return True
        return super().eventFilter(obj, event)

    def _agent_is_busy(self) -> bool:
        # Explicit flag rather than the send button's enabled state: the button
        # stays enabled while running so mid-run notes can be typed, so it no
        # longer distinguishes the two. Several callers depend on this being
        # right (the Vision/QA toggles and thread switching all refuse mid-run).
        #
        # STRICTLY the agent's own loop. A detached script does NOT count: the agent
        # is free, and `on_send` uses this to decide between answering and parking a
        # note. Counting background runs here parked every message as a note that
        # could not be read until the script finished — the exact opposite of what
        # detaching is for. Use `_anything_running()` for "is anything in flight".
        return getattr(self, "_busy", False)

    def _anything_running(self) -> bool:
        """The agent is mid-turn, OR a detached script is still going.

        The wider question, and the one that matters for the chat LIST: a detached
        run delivers its result into THIS thread when it finishes, so starting or
        switching chats meanwhile drops it into whatever conversation is open. It is
        also what keeps Stop live once the agent has gone idle.
        """
        if self._agent_is_busy() or self._pipeline_proc is not None:
            return True
        try:
            return bool(detached.active())
        except Exception:
            return False

    def set_status(self, text: str):
        # Remembered, because a detached script keeps running after the agent goes
        # idle: the status line has to say BOTH things, and only this knows the first.
        self._base_status = text
        self._render_status()

    def _render_status(self):
        """Compose the agent's own state with anything still running in the background.

        Without this the window looks completely idle the moment a run detaches — the
        agent says "Ready", and a script that will take another twenty minutes is
        invisible. The amber wins over the green on purpose: something IS running, and
        that is the more important of the two facts.
        """
        text = getattr(self, "_base_status", "Ready")
        colors = {"Ready": "green", "Thinking...": "blue", "Stopping...": "#e74c3c"}
        color  = colors.get(text, "black")
        label  = "Agent is ready to help" if text == "Ready" else text

        runs = []
        try:
            runs = detached.active()
        except Exception:
            pass
        if runs:
            name = runs[0]["label"]
            if len(name) > 24:                 # bounded, so the line cannot widen the window
                name = name[:23] + "…"
            label += f"  ·  Process: {name}"
            if len(runs) > 1:
                label += f" +{len(runs) - 1}"
            color = "#b26a00"
        project = pipeline_status.running()
        if project:
            name = os.path.basename(project.rstrip("/"))
            if len(name) > 24:
                name = name[:23] + "…"
            label += f"  ·  Pipeline: {name}"
            color = "#b26a00"

        self.status_label.setText(label)
        self.status_label.setStyleSheet(f"color: {color}; font-weight: bold;")
        self._sync_controls()

    def _sync_controls(self):
        """Put every control that depends on "is something running" into one place.

        `set_ui_busy` only knows about the AGENT, and a detached script outlives it:
        the turn ends, `set_ui_busy(False)` re-enables everything, and a run with
        twenty minutes left is left with a greyed Stop and an unlocked chat list.
        Driving both from `_anything_running()` — which now counts detached runs — keeps
        them right, and the 1 s ticker calls this so the state also follows a run that
        STARTS or FINISHES while the agent is idle, which no event would otherwise
        report.
        """
        running = self._anything_running()

        self.stop_button.setEnabled(running)
        self.stop_button.setStyleSheet(
            "background-color: #e74c3c; color: white; font-weight: bold; padding: 8px;"
            if running else
            "background-color: #bdc3c7; color: #7f8c8d; font-weight: bold; padding: 8px;"
        )
        # Switching or starting a chat while a detached run is in flight would deliver
        # its result into the wrong conversation.
        self.history_panel.setEnabled(not running)

        # Agent Options hold still while anything runs, so one task sees one setting
        # throughout; a change applies from the next message.
        panel = self.metrics_panel
        for box in (panel._qa_checkbox, panel._vision_checkbox, panel._pipeline_checkbox):
            box.setEnabled(not running)
        locked = getattr(self, "_engagement_locked", False)
        panel._engagement_checkbox.setEnabled(not running and not locked)
        panel._engagement_checkbox.setToolTip(
            "Fixed for this chat since planning began — start a new chat to change it."
            if locked else "Can be changed until the agent starts planning in this chat.")

    def set_ui_busy(self, busy: bool):
        self._busy = busy
        self.stop_button.setEnabled(busy)
        # Input stays live while the agent works: on_send routes what is typed to
        # the interjection queue instead of starting a second run. The history
        # panel stays disabled — switching chats mid-run is still unsafe.
        self.send_button.setEnabled(True)
        self.input_line.setEnabled(True)
        self.send_button.setText("Send note" if busy else "Send")
        # History panel and Stop are both set by _sync_controls() at the end of this
        # method, because a detached run keeps them locked after the agent goes idle.

        if busy:
            self.stop_button.setStyleSheet(
                "background-color: #e74c3c; color: white; font-weight: bold; padding: 8px;"
            )
            self.send_button.setStyleSheet(
                "background-color: #8e7cc3; color: white; font-weight: bold; padding: 8px; border:none;"
            )
            self.input_line.setPlaceholderText(
                "Send a note to the agent — it reads this at its next step…"
            )
        else:
            self.input_line.setPlaceholderText("")
            self.stop_button.setStyleSheet(
                "background-color: #bdc3c7; color: #7f8c8d; font-weight: bold; padding: 8px;"
            )
            self.send_button.setStyleSheet(
                "background-color: #3498db; color: white; font-weight: bold; padding: 8px; border:none;"
            )
        # Last word on Stop: the branches above only know about the agent, and a
        # detached script outlives it.
        self._sync_controls()

    # ------------------------------------------------------------------
    # Agent options
    # ------------------------------------------------------------------

    def _on_qa_toggled(self, enabled: bool):
        if self._agent_is_busy():
            # Revert the checkbox — can't change while agent is running
            self.metrics_panel._qa_checkbox.blockSignals(True)
            self.metrics_panel._qa_checkbox.setChecked(not enabled)
            self.metrics_panel._qa_checkbox.blockSignals(False)
            self.set_status("Cannot change QA Agent setting while agent is running.")
            return
        set_qa_enabled(enabled)

    def _on_vision_toggled(self, enabled: bool):
        if self._agent_is_busy():
            # Revert the checkbox — can't change while agent is running
            self.metrics_panel._vision_checkbox.blockSignals(True)
            self.metrics_panel._vision_checkbox.setChecked(not enabled)
            self.metrics_panel._vision_checkbox.blockSignals(False)
            self.set_status("Cannot change Vision Judge setting while agent is running.")
            return

        config = {"configurable": {"thread_id": self.current_thread_id}}
        try:
            self.supervisor.update_state(config, {"vision_enabled": enabled})
            state = "enabled" if enabled else "disabled"
            self.set_status(f"Vision Judge {state} for this chat.")
        except Exception as exc:
            self._set_vision_checkbox(not enabled)
            log.exception(f"Failed to update Vision Judge setting: {exc}")
            self.set_status("Could not update Vision Judge setting for this chat.")

    def _on_pipeline_toggled(self, enabled: bool):
        # Read on every model call, so it may change mid-run: it applies from the next step.
        set_auto_pipeline(enabled)
        self.set_status("Automatic pipeline compilation " + ("on." if enabled else
                        "off."))

    def _on_engagement_toggled(self, enabled: bool):
        self._apply_engagement(enabled)
        self.set_status("Engagement during script mode " + ("on — scripts may ask your input in "
                        "dialogs." if enabled else "off — scripts run without asking you."))

    def _apply_engagement(self, enabled: bool):
        # The one switch every run reads (_is_unattended_mode): the preflight that
        # refuses dialog scripts, the monitor that stops a run on an open dialog, and
        # the batch worker, which inherits it.
        os.environ["IMAGENTJ_UNATTENDED"] = "0" if enabled else "1"
        box = self.metrics_panel._engagement_checkbox
        box.blockSignals(True)
        box.setChecked(enabled)
        box.blockSignals(False)

    def _lock_engagement(self):
        """Planning has begun: keep this chat's engagement setting for the rest of it."""
        if self._engagement_locked:
            return
        self._engagement_locked = True
        self.history_manager.set_setting(
            self.current_thread_id, "engagement",
            self.metrics_panel._engagement_checkbox.isChecked())
        self._sync_controls()

    def _set_vision_checkbox(self, enabled: bool):
        checkbox = self.metrics_panel._vision_checkbox
        checkbox.blockSignals(True)
        checkbox.setChecked(enabled)
        checkbox.blockSignals(False)


    # ------------------------------------------------------------------
    # Agent lifecycle
    # ------------------------------------------------------------------

    def on_stop(self):
        if self._pipeline_proc is not None:
            self.chat_scroll.add_message('system', "Stopping the pipeline run...")
            self._stop_pipeline()
            if not (self._agent_is_busy() or detached.active()):
                return                     # nothing of the agent's to stop
        if hasattr(self, 'worker') and self.worker:
            self._stop_heartbeat()      # kill rotating prompts immediately
            self._status_bubble = None  # next set_status creates a fresh line
            self.chat_scroll.add_message('system', "Stopping agent...")
            self.worker.request_stop()
            self.set_status("Stopping...")

    def on_stop_report(self, signalled: int, stubborn: int):
        """Say what the Stop button actually achieved — not what we wish it had."""
        if stubborn:
            self.chat_scroll.add_message(
                'system',
                f"Stop sent to {signalled} running script(s), but {stubborn} did not "
                f"respond. Groovy runs inside the shared Fiji JVM and cannot be "
                f"force-killed, so it may still be running in the background. "
                f"Restart Fiji if it must be stopped for certain."
            )
        else:
            self.chat_scroll.add_message(
                'system', f"Terminated {signalled} running script(s)."
            )

    def on_watchdog_notice(self, message: str):
        self.chat_scroll.add_message('system', message)
        self.set_status("Watchdog intervened")

    def on_note_delivered(self, message: str):
        self.chat_scroll.add_message('system', message)
        self.set_status_busy_with_notes()      # the queue just shrank; recount

    def on_detached_started(self, label: str):
        """A run outlasted the wait and was handed back — say so in the transcript."""
        self.chat_scroll.add_message(
            'system',
            f"Process “{label}” moved to the background — keep chatting, the result "
            f"comes back here. Stop still ends it."
        )
        self._render_status()

    def on_detached_done(self, label: str, result: str):
        """A long script the agent did not wait for has finished."""
        self.chat_scroll.add_message(
            'system', f"Process “{label}” finished."
        )
        self._render_status()          # drop it from the status line immediately
        # Submitted as an ordinary prompt, so it is picked up by the same worker loop
        # and runs as one more serialised turn. If the agent is mid-turn right now it
        # simply queues behind it; two graph runs never overlap on one thread.
        self.worker.submit(result)

    def on_turn_started(self, prompt: str):
        """A turn began that the GUI did not start itself.

        `_execute_agent_query` marks the UI busy when the USER sends something, but it
        is not the only way a turn begins: a detached script's result and re-queued
        notes are both put straight on the worker's queue. Those turns used to run
        with the window still looking idle — blue "Send" instead of purple "Send note",
        the input in normal mode, and the history panel unlocked mid-run, which is the
        one thing it is disabled to prevent.

        Guarded on `_busy`, so the ordinary send path — which has already marked itself
        busy by the time this arrives — does not start a second tracker query.
        """
        if getattr(self, "_busy", False):
            return
        try:
            self._tracker_cb.start_query(prompt, thread_id=self.current_thread_id)
        except Exception:
            log.exception("start_query failed for a queued turn")
        self.set_status("Thinking...")
        self.set_ui_busy(True)

    def on_agent_finished(self):
        log.debug("on_agent_finished called")
        try:
            self._tracker_cb.finish_query()
        except Exception as e:
            log.exception(f"finish_query failed: {e}")
        if hasattr(self, 'worker') and self.worker._stop_requested:
            self.chat_scroll.add_message('system', "Agent stopped.")
        self._current_ai_bubble  = None
        self._ai_response_buffer = ""
        self._status_bubble      = None
        if not self._agent_had_error:
            self.set_status("Ready")
        self._agent_had_error = False
        self.set_ui_busy(False)

    def on_agent_error(self, msg: str):
        log.error(f"Agent error: {msg}")
        self._stop_heartbeat()
        self._current_ai_bubble  = None
        self._ai_response_buffer = ""
        self._status_bubble      = None
        if hasattr(self, 'worker') and self.worker._stop_requested:
            return
        self._agent_had_error    = True
        self._last_agent_error   = msg
        self.chat_scroll.add_message('error', f"Agent error:\n{msg}")
        self.status_label.setText("Error")
        self.status_label.setStyleSheet("color: red;")
        self.set_ui_busy(False)

    def _execute_agent_query(self, prompt: str):
        self._tracker_cb.start_query(prompt, thread_id=self.current_thread_id)
        self.set_status("Thinking...")
        self.set_ui_busy(True)
        self.worker.submit(prompt)

    def _post_note(self, text: str):
        """Queue a mid-run note and reflect it in the chat immediately."""
        if self.attached_files:
            self.set_status_busy_with_notes()
            self.chat_scroll.add_message(
                "system",
                "Attachments cannot be added to a running task — send the note on "
                "its own, or wait for the agent to finish."
            )
            return

        depth = interject.post(self.current_thread_id, text)
        if depth == 0:
            self.chat_scroll.add_message(
                "system",
                f"Note not queued: the limit of {interject.MAX_PENDING} pending "
                "notes was reached. Wait for the agent to read the ones already "
                "queued."
            )
            return

        self.chat_scroll.add_message("user", text)
        self.chat_scroll.add_message(
            "system",
            "Queued — the agent will read this at its next step. A long-running "
            "script has to finish first."
        )
        self.input_line.clear()
        self.history_manager.touch_thread(self.current_thread_id)
        self.set_status_busy_with_notes()

    def set_status_busy_with_notes(self):
        """Status line that also says how many notes are waiting to be read."""
        n = interject.pending(self.current_thread_id)
        if n:
            self.set_status(f"Thinking... · {n} note{'s' if n > 1 else ''} queued")
        else:
            self.set_status("Thinking...")

    def on_notes_requeued(self, count: int):
        self.chat_scroll.add_message(
            "system",
            f"The agent finished before reading {count} note"
            f"{'s' if count > 1 else ''} — sending {'them' if count > 1 else 'it'} "
            "as a new message."
        )

    # ------------------------------------------------------------------
    # Send
    # ------------------------------------------------------------------

    def on_send(self):
        user_input = self.input_line.toPlainText().strip()
        if not user_input and not self.attached_files:
            return

        # Agent already running: this is a note, not a new task. It is parked and
        # delivered at the agent's next model turn (see imagentj.interject), so
        # the run is never interrupted and nothing is thrown away.
        if self._agent_is_busy():
            self._post_note(user_input)
            return

        full_prompt = user_input
        if self.attached_files:
            file_list_str = "\n".join([f"- {p}" for p in self.attached_files])
            full_prompt  += f"\n\n[SYSTEM: The user has attached the following files/folders]:\n{file_list_str}"

        display_text = user_input if user_input else '[Attached Files]'
        self.chat_scroll.add_message('user', display_text)
        if self.attached_files:
            display_names = ", ".join([os.path.basename(p) for p in self.attached_files])
            self.chat_scroll.add_message('system', f"Sent with: {display_names}")

        self.input_line.clear()

        self._current_ai_bubble  = None
        self._ai_response_buffer = ""
        self._agent_had_error    = False

        current_title = self.history_manager._index.get(
            self.current_thread_id, {}
        ).get("title", "New Chat")
        if current_title == "New Chat" and user_input:
            self.history_manager.update_title(self.current_thread_id, user_input)
            self.history_panel.populate(self.history_manager.list_threads())
            self.history_panel.set_active(self.current_thread_id)
        else:
            self.history_manager.touch_thread(self.current_thread_id)
        self._is_new_thread = False

        self._execute_agent_query(full_prompt)
    # ------------------------------------------------------------------
    # Event handler (streaming from agent)
    # ------------------------------------------------------------------
    

    
        
        
    def _stop_heartbeat(self):
        """Stop and discard any running heartbeat timer."""
        if getattr(self, "_heartbeat", None) is not None:
            self._heartbeat.stop()
            self._heartbeat = None
            
    
    
    def handle_event(self, event: dict):  # method of ImageJAgentGUI

        # These are the subagent tool names that run for a long time with no streaming.
        _SUBAGENT_TOOLS = {"imagej_coder", "imagej_debugger",
                        "python_data_analyst", "qa_reporter", "vlm_judge"}

        # Non-subagent tool start messages (short, fire-and-forget tools)
        _TOOL_START = {
            "execute_script":            "Executing script on your images (may take a minute)…",
            "rag_retrieve_docs":         "Searching ImageJ documentation…",
            "rag_retrieve_mistakes":     "Checking past lessons learned…",
            "inspect_all_ui_windows":    "Listing open ImageJ windows…",
            "capture_ui_window":         "Reading what's on screen (taking screenshot)…",
            "extract_image_metadata":    "Reading image metadata & calibration…",
            "setup_analysis_workspace":  "Creating project workspace…",
            "search_fiji_plugins":       "Searching Fiji plugin registry…",
            "install_fiji_plugin":       "Installing Fiji plugin…",
            "internet_search":           "Searching the web…",
            "inspect_folder_tree":       "Inspecting project folder…",
            "smart_file_reader":         "Reading file…",
            "inspect_csv_header":        "Reading CSV structure…",
            "save_coding_experience":    "Saving lesson to experience database…",
            "save_markdown":             "Writing markdown document…",
            "save_reusable_script":      "Saving reusable script to library…",
            "mkdir_copy":                "Copying files…",
            "get_script_info":           "Reading script documentation…",
        }

        _TOOL_DONE = {
            "imagej_coder":              "Bio-Imaging Specialist finished writing the script.",
            "imagej_debugger":           "Debugger finished — script repaired.",
            "python_data_analyst":       "Data Scientist finished.",
            "execute_script":            "Script execution complete.",
            "qa_reporter":               "QA report generated.",
            "vlm_judge":                 "Vision Judge inspection complete.",
            "setup_analysis_workspace":  "Project workspace ready.",
            "install_fiji_plugin":       "Plugin installed — please restart Fiji.",
        }
    
        # ── Helper: upsert the single status line ────────────────────────────────
        def set_status(text: str):
            if self._status_bubble is None:
                self._status_bubble = self.chat_scroll.add_message('system', text)
            else:
                self._status_bubble.update_text(text)
    
        for node_name, node_data in event.items():
            if "Middleware" in node_name:
                continue
            if node_name == "tools":
                continue  # handled separately below

            messages = node_data.get("messages", []) if isinstance(node_data, dict) else []

            for msg in messages:
                content    = _extract_text(getattr(msg, "content", "") or "")
                tool_calls = getattr(msg, "tool_calls", None) or []
                msg_type   = getattr(msg, "type", "") or ""

                # skip human / tool-result messages
                if msg_type in ("human", "tool"):
                    continue

                # ── AI text (supervisor speaking to user) ─────────────────────
                # Show content whenever present — including when tool_calls is also
                # set (the supervisor's MANDATORY NARRATION comes through as a
                # message with both content and tool_calls on the same object).
                if content:
                    self._stop_heartbeat()
                    self._status_bubble = None

                    if self._current_ai_bubble is None:
                        self._ai_response_buffer = content
                        self._current_ai_bubble  = self.chat_scroll.add_message('ai', content)
                    else:
                        self._ai_response_buffer += content
                        self._current_ai_bubble.update_text(self._ai_response_buffer)

                # ── Tool call announcements ───────────────────────────────────
                if tool_calls:
                    self._current_ai_bubble = None
                    for tc in tool_calls:
                        name = tc.get("name", "") if isinstance(tc, dict) else getattr(tc, "name", "")
                        args = tc.get("args", {}) if isinstance(tc, dict) else getattr(tc, "args", {})

                        if _starts_planning(name, args):
                            self._lock_engagement()

                        # routing announcement for deepagents "task" tool
                        if name == "export_pipeline":
                            self._pipeline_project = args.get("project_root", "")
                        if name == "task":
                            agent_type = args.get("subagent_type", "Specialist")
                            desc       = args.get("description", "")
                            short_desc = (desc[:120] + "…") if len(desc) > 120 else desc
                            set_status(f"Routing to {agent_type}: {short_desc}")
                        elif name in _SUBAGENT_TOOLS:
                            self._stop_heartbeat()
                            self._heartbeat = SubagentHeartbeatTimer(name, set_status)
                            self._heartbeat.start()
                        else:
                            status = _TOOL_START.get(name) or f"Running {name.replace('_', ' ').title()}…"
                            set_status(status)
    
        # ── Tool completion ───────────────────────────────────────────────────────
        if "tools" in event:
            for tool_msg in event["tools"].get("messages", []):
                name    = getattr(tool_msg, "name", "")
                content = getattr(tool_msg, "content", "")
    
                if name == "setup_analysis_workspace":
                    self._tracker_cb.notify_workspace_created(str(content))
                if name == "export_pipeline":
                    self._set_pipeline_project(self._pipeline_project)
                    self._announce_pipeline_export(self._pipeline_project, str(content))
    
                # Always stop the heartbeat when any tool (subagent or not) finishes
                if name in _SUBAGENT_TOOLS:
                    self._stop_heartbeat()
    
                done_text = _TOOL_DONE.get(name)
                if done_text:
                    set_status(done_text)
                elif name and name != "task":
                    set_status(f"{name.replace('_', ' ').title()} — done.")

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = ImageJAgentGUI()
    window.show()
    sys.exit(app.exec())
