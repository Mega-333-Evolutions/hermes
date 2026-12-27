"""Voice Note to Task for Telegram (Beta, ``platforms.telegram.voice_note_task``).

A qualifying voice note (normally at least 10 seconds; a shorter note whose
transcript is dense still qualifies — content decides, not seconds alone)
does not enter the session at once. The chat is asked, with buttons, whether
the note should become a dedicated task or continue in the same session.
While that ask is pending, every further voice note and text message from
the chat joins the same pending bundle — nothing auto-enters the session and
splits the thought — and one button press acts on the whole bundle. No press
within 30 seconds routes the bundle into the same session as one turn; at
20-25 seconds an "Add 30 seconds more" button appears and extends the wait
by 30 seconds (60 seconds total from a fresh ask).

A dedicated task is a kanban card (durable, visible, survives restart; the
kanban engine, board and dispatcher are untouched — only the Telegram
presentation is new). The card body carries the cleaned instruction beside
the exact words, the originating chat is subscribed automatically, and a
rich card in the chat shows title, status badge, collapsible exact words and
cleaned instruction, live state edited in place, and Cancel / View result
buttons. Completion replies in the voice note's thread with the full,
unclipped result. While a voice-note task runs in a chat, a new voice note's
ask gains an "Add to running task" button; replying directly to the task
card attaches the note to that card as an amendment in exact words, which
the worker picks up from the card comments at its next step (or as the next
pending item on the same card when it has already passed that point).

This module is the state machine, qualification, cleaning, rendering and
kanban frontend operations. The runner mixin (``gateway/run_voice_task.py``)
owns interception, timers and delivery; the kanban notifier calls back into
it for the rich completion presentation. Beta, off by default: when off,
nothing here runs and voice notes behave exactly as before.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from html import escape
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

ASK_TIMEOUT_SECONDS = 30.0
EXTEND_OFFER_AFTER_SECONDS = 20.0
EXTEND_BY_SECONDS = 30.0
QUALIFY_MIN_SECONDS = 10.0
# A shorter note still qualifies when its transcript is dense: many words, or
# several instruction-shaped sentences packed into a few seconds.
DENSE_MIN_WORDS = 25
DENSE_MIN_CHARS = 140
DENSE_SENTENCE_WORDS = 15
CALLBACK_PREFIX = "vt:"
CARD_POLL_SECONDS = 15.0

# Kanban statuses that end a card's live presentation, mapped to the badge
# word the card shows. Everything else is presented as running/queued.
_TERMINAL_BADGES = {
    "done": "Done",
    "blocked": "Blocked",
    "archived": "Cancelled",
    "failed": "Failed",
    "crashed": "Failed",
    "gave_up": "Failed",
    "timed_out": "Failed",
}
_BADGE_STYLES = {
    "Done": "success",
    "Running": "primary",
    "Queued": "primary",
    "Blocked": "danger",
    "Failed": "danger",
    "Cancelled": "danger",
    "Waiting": "primary",
}


def voice_note_task_enabled(user_config: dict[str, Any] | None,
                            platform_key: str | None = None) -> bool:
    """True only on Telegram when ``platforms.telegram.voice_note_task`` is on.

    A Beta, off by default. Defensive reads only — a malformed config reads
    as off, never raises (same shape as ``task_end_line_enabled``).
    """
    if str(platform_key or "") != "telegram":
        return False
    platforms = (user_config or {}).get("platforms") if isinstance(user_config, dict) else None
    telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
    return bool(telegram.get("voice_note_task", False)) if isinstance(telegram, dict) else False


def qualifies(duration_seconds: float | None, transcript: str) -> bool:
    """Whether a voice note earns the dedicated-task ask.

    Normally at least 10 seconds. Length is not a hard rejection: a shorter
    note whose transcript carries a lot (dense wording, several sentences)
    still qualifies. An empty transcript never qualifies on content; a long
    note with no transcript (STT unavailable) still qualifies on duration so
    the owner decides, with the exact words recorded as unavailable.
    """
    text = " ".join(str(transcript or "").split())
    if duration_seconds is not None and duration_seconds >= QUALIFY_MIN_SECONDS:
        return True
    if not text:
        return False
    words = len(text.split())
    if words >= DENSE_MIN_WORDS or len(text) >= DENSE_MIN_CHARS:
        return True
    sentences = [s for s in re.split(r"[.!?]+", text) if s.strip()]
    return len(sentences) >= 2 and words >= DENSE_SENTENCE_WORDS


@dataclass
class BundleItem:
    """One held message: a voice note's exact words, or a text message."""

    kind: str  # "voice" | "text"
    exact: str
    message_id: Optional[str] = None
    duration_seconds: Optional[float] = None
    event: Any = None  # the held MessageEvent (delivery anchors, media)


@dataclass
class PendingBundle:
    """The pending ask for one session: every held message, one decision."""

    token: str
    session_key: str
    chat_key: str
    items: list[BundleItem] = field(default_factory=list)
    created_at: float = field(default_factory=time.monotonic)
    deadline: float = 0.0
    extended: bool = False
    ask_message_id: Optional[str] = None
    running_task_id: Optional[str] = None  # voice-note task running in this chat
    source: Any = None
    timer: Any = None  # asyncio.Task owned by the runner mixin
    resolved: bool = False

    def __post_init__(self) -> None:
        if not self.deadline:
            self.deadline = self.created_at + ASK_TIMEOUT_SECONDS

    @property
    def exact_words(self) -> str:
        return "\n\n".join(item.exact for item in self.items if item.exact.strip())

    @property
    def last_message_id(self) -> Optional[str]:
        for item in reversed(self.items):
            if item.message_id:
                return item.message_id
        return None

    def add(self, item: BundleItem, *, now: float | None = None) -> None:
        """Join the bundle; the wait restarts from the newest message."""
        self.items.append(item)
        moment = time.monotonic() if now is None else now
        self.deadline = max(self.deadline, moment + ASK_TIMEOUT_SECONDS) \
            if self.extended else moment + ASK_TIMEOUT_SECONDS

    def extend(self, *, now: float | None = None) -> bool:
        """The "Add 30 seconds more" press: +30s once (60s total when fresh)."""
        if self.extended or self.resolved:
            return False
        self.extended = True
        self.deadline += EXTEND_BY_SECONDS
        return True

    def extend_offer_due(self, *, now: float | None = None) -> bool:
        """True in the 20-25s window of the current wait, before extension."""
        if self.extended or self.resolved:
            return False
        moment = time.monotonic() if now is None else now
        remaining = self.deadline - moment
        return 0 < remaining <= ASK_TIMEOUT_SECONDS - EXTEND_OFFER_AFTER_SECONDS + 5.0 \
            and remaining <= 10.0

    def expired(self, *, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        return not self.resolved and moment >= self.deadline


@dataclass
class VoiceCard:
    """A dedicated task card as presented in its originating chat."""

    task_id: str
    token: str
    session_key: str
    chat_key: str
    title: str
    exact_words: str
    cleaned: str
    card_message_id: Optional[str] = None
    voice_message_id: Optional[str] = None
    source: Any = None
    created_at: float = field(default_factory=time.time)
    amendments: list[str] = field(default_factory=list)
    last_rendered: str = ""
    poller: Any = None
    finished: bool = False


class VoiceTaskStore:
    """In-process state: pending asks by session, live cards by chat/task.

    Durable truth stays on the kanban card and its subscription metadata, so
    completion still presents richly after a restart even though pending
    asks and live polling are process-local.
    """

    def __init__(self) -> None:
        self.pending: dict[str, PendingBundle] = {}
        self.cards: dict[str, VoiceCard] = {}  # task_id -> card
        self._by_token: dict[str, Any] = {}

    def new_token(self) -> str:
        return secrets.token_hex(6)

    def open_bundle(self, *, session_key: str, chat_key: str, source: Any,
                    running_task_id: Optional[str] = None) -> PendingBundle:
        bundle = PendingBundle(token=self.new_token(), session_key=session_key,
                               chat_key=chat_key, source=source,
                               running_task_id=running_task_id)
        self.pending[session_key] = bundle
        self._by_token[bundle.token] = bundle
        return bundle

    def close_bundle(self, bundle: PendingBundle) -> None:
        bundle.resolved = True
        if self.pending.get(bundle.session_key) is bundle:
            self.pending.pop(bundle.session_key, None)
        self._by_token.pop(bundle.token, None)

    def register_card(self, card: VoiceCard) -> None:
        self.cards[card.task_id] = card
        self._by_token[card.token] = card

    def by_token(self, token: str) -> Any:
        return self._by_token.get(token)

    def running_card_for_chat(self, chat_key: str) -> Optional[VoiceCard]:
        for card in self.cards.values():
            if card.chat_key == chat_key and not card.finished:
                return card
        return None

    def card_by_message_id(self, chat_key: str, message_id: Any) -> Optional[VoiceCard]:
        if not message_id:
            return None
        for card in self.cards.values():
            if card.chat_key == chat_key and str(card.card_message_id or "") == str(message_id):
                return card
        return None


def chat_key_for(source: Any) -> str:
    platform = getattr(getattr(source, "platform", None), "value", "") or "telegram"
    return f"{platform}:{getattr(source, 'chat_id', '')}:{getattr(source, 'thread_id', '') or ''}"


# --- Cleaned instruction -----------------------------------------------------

_CLEAN_SYSTEM = (
    "You turn a transcribed voice note into one clear task instruction. "
    "Keep every requirement, name, number and constraint from the exact "
    "words; remove filler, repetition and false starts. Reply with the "
    "instruction only, in the same language as the note, no preamble, no "
    "markdown headings. If the note asks a question, keep it as a question "
    "to answer. Never add requirements that were not spoken."
)


def tidy_exact(exact: str) -> str:
    """Deterministic fallback cleaning when the auxiliary call is unavailable."""
    text = " ".join(str(exact or "").split()).strip()
    text = re.sub(r"\b(um+|uh+|erm+|hmm+)\b[,\s]*", "", text, flags=re.IGNORECASE)
    text = " ".join(text.split()).strip(" ,")
    if text and text[0].islower():
        text = text[0].upper() + text[1:]
    if text and text[-1] not in ".!?":
        text += "."
    return text


def clean_instruction(exact: str, *, caller: Optional[Callable[..., Any]] = None) -> str:
    """One auxiliary call for the cleaned instruction; tidy fallback on failure.

    Runs on the auxiliary direct caller (task ``voice_task_clean``, pin-able
    via ``auxiliary.voice_task_clean``) with only the exact words — no system
    prompt, memory, tools, or session history. The exact words are always
    kept beside the result, so a cleaning miss never loses the instruction.
    """
    exact = str(exact or "").strip()
    if not exact:
        return ""
    if caller is None:
        try:
            from agent.auxiliary_client import call_llm

            caller = call_llm
        except Exception:
            return tidy_exact(exact)
    try:
        response = caller(
            task="voice_task_clean",
            messages=[
                {"role": "system", "content": _CLEAN_SYSTEM},
                {"role": "user", "content": exact[:6000]},
            ],
            max_tokens=600,
            temperature=None,
            timeout=20.0,
            reasoning_config={"enabled": False},
        )
        cleaned = " ".join(str(response.choices[0].message.content or "").split()).strip()
        return cleaned or tidy_exact(exact)
    except Exception:
        logger.debug("voice-task cleaning call failed; using tidy fallback", exc_info=True)
        return tidy_exact(exact)


def task_title(cleaned: str, exact: str = "") -> str:
    """A short card title from the cleaned instruction's first clause."""
    text = " ".join(str(cleaned or exact or "").split()).strip()
    text = re.split(r"[.!?\n]", text, maxsplit=1)[0].strip()
    if len(text) > 80:
        text = text[:79].rstrip() + "…"
    return text or "Voice note task"


def task_body(*, cleaned: str, exact: str, origin: str = "") -> str:
    """The kanban card body: cleaned instruction beside the exact words."""
    parts = [
        "## Instruction (cleaned from voice note)",
        cleaned or "(no cleaned instruction)",
        "",
        "## Exact words",
        exact or "(transcription unavailable)",
        "",
        "Work this task in this separate session with your own todo list. "
        "Amendments and corrections from the originating chat arrive as "
        "comments on this card: check the card comments before each major "
        "step and fold every amendment in; if an amendment arrives after "
        "the point it changes, treat it as the next pending item on this "
        "same card rather than dropping it. Report the full result when "
        "completing the card — it is delivered back to the originating chat.",
    ]
    if origin:
        parts += ["", f"Origin: {origin}"]
    return "\n".join(parts)


def amendment_body(exact: str) -> str:
    """A correction attached to a running card, in exact words."""
    return (
        "Amendment from the originating chat (exact words):\n\n"
        f"{exact.strip()}\n\n"
        "Fold this into the task at your next step. If you have already "
        "passed the point it changes, treat it as the next pending item on "
        "this same card."
    )


# --- Rendering (Telegram rich HTML, frontend only) ---------------------------

def _button(label: str, action: str, style: Optional[str] = None) -> str:
    # Rich HTML button markup directly (the shape mtproto_rich.rich_button
    # emits), so core gateway code gains no new plugin crossing.
    style_attr = f' style="{escape(style, quote=True)}"' if style else ""
    return (f'<tg-button type="callback_data"{style_attr} '
            f'data="{escape(action, quote=True)}">{escape(label)}</tg-button>')


def _badge(word: str) -> str:
    style = _BADGE_STYLES.get(word, "primary")
    return f'<tg-button type="disabled" style="{style}">{escape(word)}</tg-button>'


def _button_row(buttons: list[str]) -> str:
    return "<tg-button-row>" + "".join(buttons) + "</tg-button-row>"


def status_badge_word(status: str) -> str:
    status = str(status or "").strip().lower()
    if status in _TERMINAL_BADGES:
        return _TERMINAL_BADGES[status]
    if status in {"ready", "todo", "triage", "scheduled"}:
        return "Queued"
    return "Running"


def _details(summary: str, body: str) -> str:
    body_html = escape(body.strip() or "(empty)").replace("\n", "<br />")
    return f"<details><summary>{escape(summary)}</summary><p>{body_html}</p></details>"


def render_ask_html(bundle: PendingBundle, *, show_extend: bool = False) -> str:
    """The ask card: whole bundle, one decision, professional wording."""
    count = len(bundle.items)
    notes = "voice note" if count == 1 and bundle.items[0].kind == "voice" else "messages"
    parts = [
        f"<h2>Voice note task {_badge('Waiting')}</h2>",
        f"<p>{count} {notes} held together. Run this as a dedicated task in a "
        "separate session, or continue in this session? Without a choice, it "
        "continues in this session as one turn.</p>",
        _details("Exact words", bundle.exact_words),
    ]
    buttons = [
        _button("Dedicated task", f"{CALLBACK_PREFIX}{bundle.token}:task", "primary"),
        _button("Same session", f"{CALLBACK_PREFIX}{bundle.token}:same"),
    ]
    if bundle.running_task_id:
        buttons.append(_button("Add to running task",
                               f"{CALLBACK_PREFIX}{bundle.token}:add", "success"))
    parts.append(_button_row(buttons))
    if show_extend and not bundle.extended:
        parts.append(_button_row([
            _button("Add 30 seconds more", f"{CALLBACK_PREFIX}{bundle.token}:extend"),
        ]))
    return "".join(parts)


def render_card_html(card: VoiceCard, *, status: str, live_state: str = "",
                     result: str = "") -> str:
    """The rich task card: title, status badge, collapsibles, live state."""
    word = status_badge_word(status)
    parts = [
        f"<h2>{escape(card.title)} {_badge(word)}</h2>",
        f"<p>Task <code>{escape(card.task_id)}</code> · {escape(word)}</p>",
    ]
    if live_state.strip():
        parts.append(f"<p>{escape(live_state.strip())}</p>")
    parts.append(_details("Exact words", card.exact_words))
    parts.append(_details("Cleaned instruction", card.cleaned))
    for index, amendment in enumerate(card.amendments, start=1):
        parts.append(_details(f"Amendment {index} (exact words)", amendment))
    if result.strip():
        parts.append(_details("Result", result))
    buttons = []
    if word not in {"Done", "Cancelled", "Failed"}:
        buttons.append(_button("Cancel task", f"{CALLBACK_PREFIX}{card.token}:cancel", "danger"))
    buttons.append(_button("View result", f"{CALLBACK_PREFIX}{card.token}:result", "primary"))
    parts.append(_button_row(buttons))
    return "".join(parts)


def render_completion_text(*, title: str, status: str, result: str,
                           task_end_line: str = "") -> str:
    """Full, unclipped completion reply for the voice note's thread."""
    word = status_badge_word(status)
    head = f"Task {word.lower()}: {title}"
    body = str(result or "").strip() or "(the task reported no result text)"
    text = f"{head}\n\n{body}"
    if task_end_line.strip():
        text += f"\n\n{task_end_line.strip()}"
    return text


def completion_task_end_line(*, enabled: bool, title: str, status: str,
                             elapsed_seconds: float, event_count: int = 0) -> str:
    """The task-end line for a finished card, only when that Beta is on."""
    if not enabled:
        return ""
    try:
        from gateway.task_end_line import TaskEndStats, format_task_end_line

        word = status_badge_word(status)
        verdict = "Done" if word == "Done" else f"Not done: task {word.lower()}"
        stats = TaskEndStats(
            elapsed_seconds=max(float(elapsed_seconds or 0.0), 0.0),
            tool_calls=max(int(event_count or 0), 0),
            assistant_messages=1,
            messages_sent=1,
            edited_files=0, lines_added=0, lines_removed=0,
            has_line_deltas=False, commands=0, turn_number=1, tokens=None,
        )
        clause = f"Done: {title}" if word == "Done" else verdict
        return format_task_end_line(stats, clause)
    except Exception:
        logger.debug("voice-task completion line failed; omitted", exc_info=True)
        return ""


# --- Kanban frontend operations (backend untouched) --------------------------

def _board_conn():
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    return kb, kbc.connect()


def create_voice_task(*, title: str, body: str, assignee: str,
                      idempotency_key: str) -> str:
    """Create the kanban card; the dispatcher spawns its separate session."""
    kb, conn = _board_conn()
    try:
        return kb.create_task(
            conn, title=title, body=body, assignee=assignee or "default",
            created_by="voice-note-task", idempotency_key=idempotency_key,
        )
    finally:
        conn.close()


def subscribe_voice_task(*, task_id: str, source: Any, metadata: dict[str, Any]) -> None:
    """Auto-subscribe the originating chat (notify leg; rich presentation)."""
    from hermes_cli import kanban_db_notify as kbn

    _kb, conn = _board_conn()
    try:
        kbn.add_notify_sub(
            conn, task_id=task_id, platform="telegram",
            chat_id=str(getattr(source, "chat_id", "") or ""),
            thread_id=str(getattr(source, "thread_id", "") or "") or None,
            user_id=str(getattr(source, "user_id", "") or "") or None,
            chat_type=str(getattr(source, "chat_type", "") or "") or None,
            delivery_mode="notify",
            delivery_metadata=metadata,
        )
    finally:
        conn.close()


def amend_voice_task(task_id: str, exact: str) -> None:
    """Attach a correction to the running card as an amendment comment."""
    kb, conn = _board_conn()
    try:
        kb.add_comment(conn, task_id, "voice-note-task", amendment_body(exact))
    finally:
        conn.close()


def cancel_voice_task(task_id: str) -> bool:
    """Cancel via the existing archive transition (stops a running worker)."""
    kb, conn = _board_conn()
    try:
        return bool(kb.archive_task(conn, task_id))
    finally:
        conn.close()


def read_voice_task(task_id: str) -> Optional[dict[str, Any]]:
    """Current card state for live rendering: status, result, last activity."""
    kb, conn = _board_conn()
    try:
        task = kb.get_task(conn, task_id)
        if task is None:
            return None
        events = kb.list_events(conn, task_id)
        comments = kb.list_comments(conn, task_id)
        last_activity = ""
        if comments:
            last = comments[-1]
            last_activity = " ".join(str(getattr(last, "body", "") or "").split())[:200]
        elif events:
            last_activity = str(getattr(events[-1], "kind", "") or "")
        result = str(getattr(task, "result", "") or "")
        if not result:
            run = kb.latest_run(conn, task_id) if hasattr(kb, "latest_run") else None
            result = str(getattr(run, "summary", "") or "") if run else ""
        return {
            "status": str(getattr(task, "status", "") or ""),
            "title": str(getattr(task, "title", "") or ""),
            "result": result,
            "last_activity": last_activity,
            "event_count": len(events),
            "created_at": getattr(task, "created_at", None),
            "started_at": getattr(task, "started_at", None),
            "completed_at": getattr(task, "completed_at", None),
            "last_heartbeat_at": getattr(task, "last_heartbeat_at", None),
        }
    finally:
        conn.close()
