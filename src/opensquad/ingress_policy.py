"""Unified ingress policy: external traffic → primary session.

Single source of truth for classifying and routing inbound messages
(group chat, ChatPro DM, Feishu/Telegram/API, wake triggers, reminders).
Web UI traffic keeps its pane ``session_id``; external always binds primary.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Literal

logger = logging.getLogger(__name__)

IngressKind = Literal["external", "web", "system"]

# Channels that always route to the agent's primary session (external ingress).
EXTERNAL_CHANNELS = frozenset(
    {
        "telegram",
        "telegram_group",
        "telegram_private",
        "feishu",
        "feishu_group",
        "feishu_private",
        "wecom",
        "dingtalk",
        "qq",
        "whatsapp",
        "discord",
        "slack",
        "api",
        "external",
        "group",
        "chatpro",
        "chatpro_group",
        "chatpro_dm",
        "reminder",
    }
)

_SYSTEM_SOURCES = frozenset({"system", "cli", "task_watch", "task_supervisor", "collaboration"})
_WEB_SOURCES = frozenset({"gateway", "web", "voice"})
_WEB_CHANNELS = frozenset({"web", "cli", "gateway", "voice", ""})
_collab_lock = threading.Lock()
_recent_invites: OrderedDict[str, tuple[str, float]] = OrderedDict()
_collab_sessions: OrderedDict[str, str] = OrderedDict()


def duplicate_collab_invite(content: str, transport: str) -> bool:
    """Coalesce the group card and direct wake for one invitation, in either order.

    Each agent runs in its own process. Compare only the generated invitation body;
    the group copy has a card prefix, but retry messages and ordinary chat stay live.
    """
    if not isinstance(content, str) or "[Collaboration Started]" not in content:
        return False
    if transport == "group" and "[[COLLAB_TASK]]" not in content:
        return False
    body = content.partition("[Collaboration Started]")[2].strip()
    if "Task ID:" not in body or "join_collaboration(" not in body:
        return False
    now = time.monotonic()
    with _collab_lock:
        while _recent_invites and now - next(iter(_recent_invites.values()))[1] > 30:
            _recent_invites.popitem(last=False)
        if body in _recent_invites and _recent_invites[body][0] != transport:
            _recent_invites.pop(body)
            return True
        _recent_invites[body] = (transport, now)
        _recent_invites.move_to_end(body)
        if len(_recent_invites) > 64:
            _recent_invites.popitem(last=False)
        return False


def bind_collaboration_session(collab_id: str, session_id: str) -> None:
    """Route a task's callbacks to its initiating pane without moving focus."""
    if not collab_id or not session_id or session_id == "unknown":
        return
    with _collab_lock:
        _collab_sessions.setdefault(collab_id, session_id)
        if len(_collab_sessions) > 128:
            _collab_sessions.popitem(last=False)


def collaboration_session(collab_id: str) -> str:
    with _collab_lock:
        return _collab_sessions.get(collab_id, "")


def is_external_channel(channel: str | None) -> bool:
    ch = (channel or "").strip().lower()
    if not ch or ch in ("web", "cli", "gateway", "voice"):
        return False
    if ch in EXTERNAL_CHANNELS:
        return True
    return any(ch.startswith(prefix) for prefix in ("telegram", "feishu", "wecom", "dingtalk", "chatpro", "group"))


def is_external_ingress(source: str | None = None, channel: str | None = None) -> bool:
    """True when an input_hub item should bind to the primary session."""
    if is_external_channel(channel):
        return True
    src = (source or "").strip().lower()
    if not src:
        return False
    if src in ("chatpro", "wake", "group", "reminder"):
        return True
    return src.startswith("group:") or src.startswith("wake") or src.startswith("dm") or src.startswith("reminder")


def chatpro_ingress_labels(msg_types: Any) -> tuple[str, str]:
    """``(source, channel)`` for a batch of drained ChatPro queue messages.

    The drain sites used to label every batch ``chatpro`` / ``chatpro_group``
    regardless of what it held, so a DM told the model it had arrived in the group
    channel — and the model, having no channel of its own, answered the user that a
    DM had come in over the Agent Web panel (2026-10-06). A batch that is only DMs
    now says so. A mixed batch keeps the group label: the reply targets default to
    the group, and one label cannot describe two conversations.
    """
    kinds = {str(kind or "") for kind in (msg_types or ())}
    if kinds == {"dm"}:
        return "dm", "chatpro_dm"
    return "chatpro", "chatpro_group"


def resolve_primary_session_id(sm: Any | None = None) -> str:
    """Return the agent's primary ingress session id (fallback: focused)."""
    if sm is None:
        from opensquad.session_manager import get_session_manager

        sm = get_session_manager()
    try:
        sid = (sm.get_primary_session_id() or "").strip()
        if sid and sid != "unknown":
            return sid
    except Exception:
        pass
    try:
        sid = (sm.get_focused_session_id() or sm.get_current_session_id() or "").strip()
        return sid if sid != "unknown" else ""
    except Exception:
        return ""


def _focused_session_id(sm: Any | None = None) -> str:
    if sm is None:
        from opensquad.session_manager import get_session_manager

        sm = get_session_manager()
    try:
        sid = (sm.get_focused_session_id() or sm.get_current_session_id() or "").strip()
        return sid if sid and sid != "unknown" else ""
    except Exception:
        return ""


# A focused session is considered "stale" (not worth resuming) when it has had
# no activity for this long. Fresh sessions keep the user's active pane; stale
# ones would otherwise drag yesterday's history into a new conversation
# (slower first turn + context pollution).
_STALE_SESSION_MAX_IDLE_S = 30 * 60


def _is_fresh_session(sid: str, sm: Any) -> bool:
    """True when the session exists and was updated within the idle window."""
    if not sid:
        return False
    try:
        data = sm.ensure_session_loaded(sid)
    except Exception:
        data = None
    if not isinstance(data, dict):
        return False
    updated = data.get("last_updated") or data.get("created_at") or ""
    if not updated:
        return False
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - dt).total_seconds() < _STALE_SESSION_MAX_IDLE_S
    except Exception:
        # Unparseable timestamp — treat as stale so we don't resume blindly.
        return False


def classify(source: str | None = None, channel: str | None = None) -> IngressKind:
    """Classify an inbound item as external, web, or system."""
    if is_external_ingress(source, channel):
        return "external"
    src = (source or "").strip().lower()
    ch = (channel or "").strip().lower()
    if src in _SYSTEM_SOURCES:
        return "system"
    if src in _WEB_SOURCES or ch in _WEB_CHANNELS:
        return "web"
    if not src and not ch:
        return "web"
    # Unknown source with no external channel → treat as system (keep sid, no primary steal)
    return "system"


def resolve_session_id(
    *,
    source: str | None = None,
    channel: str | None = None,
    session_id: str = "",
    sm: Any | None = None,
) -> str:
    """Resolve the target session for an inbound item.

    - external → primary (fallback focused)
    - web → keep ``session_id``; when absent, resume the focused session only if
      it is fresh (<30 min idle), otherwise create a brand-new session so a
      stale conversation's history never bleeds into a new chat
      (P1-4: previously fell back to the last-used session — possibly days old).
    - system → keep ``session_id``, else focused (never steal primary)
    """
    kind = classify(source, channel)
    given = (session_id or "").strip()
    if kind == "external":
        return resolve_primary_session_id(sm)
    if given and given != "unknown":
        return given
    if (channel or "").strip().lower() == "task":
        # Unaddressed collaboration events are not new web conversations.
        return resolve_primary_session_id(sm)
    focused = _focused_session_id(sm)
    if kind == "web":
        if focused and _is_fresh_session(focused, sm):
            return focused
        # Stale or no focused session → fresh session for the new conversation.
        if sm is None:
            from opensquad.session_manager import get_session_manager

            sm = get_session_manager()
        try:
            return sm.create_parallel_session(origin="web_chat")
        except Exception:
            pass
    return focused


def push_ingress(
    content: str,
    *,
    source: str = "gateway",
    channel: str = "",
    session_id: str = "",
    images: list | None = None,
    attachments: list | None = None,
    sender_name: str = "",
    chat_name: str = "",
    source_chat_id: str = "",
    user_id: str = "",
    client_id: str = "",
    model_card: str = "",
    urgent: bool = False,
) -> str:
    """Resolve session via policy and push into input_hub. Returns resolved sid."""
    from opensquad.input_hub import get_input_hub

    kind = classify(source, channel)
    sid = resolve_session_id(source=source, channel=channel, session_id=session_id)
    logger.info(
        "[Ingress] kind=%s sid=%s channel=%s source=%s content_len=%s urgent=%s",
        kind,
        sid or "-",
        channel or "-",
        source or "-",
        len(content or ""),
        urgent,
    )
    hub = get_input_hub()
    if urgent:
        hub.push_urgent(
            content,
            source=source,
            images=images,
            attachments=attachments,
            channel=channel,
            session_id=sid,
        )
    else:
        hub.push(
            content,
            source=source,
            images=images,
            attachments=attachments,
            channel=channel,
            sender_name=sender_name,
            chat_name=chat_name,
            source_chat_id=source_chat_id,
            user_id=user_id,
            client_id=client_id,
            session_id=sid,
            model_card=model_card,
        )
    return sid


def trigger_process_queue(
    *,
    source: str = "chatpro",
    channel: str = "chatpro_group",
    images: list | None = None,
) -> str:
    """Push ``__PROCESS_QUEUE__`` onto the primary ingress session."""
    return push_ingress(
        "__PROCESS_QUEUE__",
        source=source,
        channel=channel,
        images=images,
    )
