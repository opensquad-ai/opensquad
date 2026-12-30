"""Group history queries. Persisted message IDs resolve to exact, group-local sort keys."""

import json
import re
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import and_, asc, desc, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Message, beijing_now, utc_epoch_ms
from app.schemas import AttachmentResponse, MessageResponse


def _utc_aware(dt: datetime) -> datetime:
    """Per models.py policy all DB timestamps are UTC, but the DateTime columns
    are timezone-naive so reads come back as naive datetimes. Promote them to
    UTC-aware for arithmetic with beijing_now() (which returns UTC-aware)."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def timestamp_us(dt: datetime) -> int:
    """Retain the database precision when several messages share an epoch millisecond."""
    return (utc_epoch_ms(dt.replace(microsecond=0)) or 0) * 1000 + dt.microsecond


def format_message_response(msg: Message, *, sender_name: str | None = None) -> MessageResponse:
    """Unified message conversion logic, including recall status calculation"""
    mentions = json.loads(msg.mentions) if msg.mentions else []

    attachments_list = []
    # Check if attachments are loaded, to avoid MissingGreenlet errors in async context
    state = inspect(msg)
    if "attachments" not in state.unloaded and msg.attachments:
        for att in list(msg.attachments):
            size_value = 0
            if att.size:
                try:
                    size_value = int(att.size)
                except ValueError:
                    size_match = re.match(r"(\d+(?:\.\d+)?)", str(att.size))
                    if size_match:
                        size_value = int(float(size_match.group(1)))

            attachments_list.append(
                AttachmentResponse(
                    id=str(att.id),
                    message_id=str(att.message_id),
                    name=str(att.name) if att.name else "",
                    size=str(size_value),
                    url=str(att.url) if att.url else "",
                    type=str(att.type) if att.type else "",
                    duration=getattr(att, "duration", None),
                )
            )

    # Prefer explicit name; else use eager-loaded sender relation when available
    resolved_name = (sender_name or "").strip() or None
    if not resolved_name and "sender" not in state.unloaded and getattr(msg, "sender", None) is not None:
        resolved_name = (getattr(msg.sender, "name", None) or "").strip() or None

    # Compute in real-time whether recall can be undone (within 2 minutes)
    can_undo = False
    is_deleted = bool(msg.is_deleted) if msg.is_deleted else False
    if is_deleted:
        time_since_sent = beijing_now() - _utc_aware(msg.timestamp)
        can_undo = time_since_sent.total_seconds() < 120

    return MessageResponse(
        id=str(msg.id),
        sender_id=str(msg.sender_id),
        group_id=str(msg.group_id),
        content=str(msg.content) if msg.content else "",
        timestamp=utc_epoch_ms(msg.timestamp),
        timestamp_us=timestamp_us(msg.timestamp),
        type=msg.type,
        sender_name=resolved_name,
        attachments=attachments_list,
        is_pinned=bool(msg.is_pinned) if msg.is_pinned else False,
        reply_to_id=str(msg.reply_to_id) if msg.reply_to_id else None,
        is_edited=bool(msg.is_edited) if msg.is_edited else False,
        is_deleted=is_deleted,
        can_undo=can_undo,
        deleted_at=utc_epoch_ms(msg.deleted_at),
        mentions=mentions,
    )


def _to_naive_utc(raw: str) -> datetime | None:
    """Parse ISO-8601 or epoch-ms into the naive-UTC datetime the columns hold.

    Returns ``None`` when the value is not a timestamp at all, so callers can
    tell "not a time" apart from "unparseable time".
    """
    value = (raw or "").strip()
    if not value:
        return None
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError, OSError):
        pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        try:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        except OverflowError:
            return None
    return parsed


def _parse_before_cursor(before: str) -> tuple[str | None, datetime | None]:
    """Resolve a ``before`` cursor to (message_id, timestamp).

    Callers disagree on what this cursor means: the chat list pages by the oldest
    message it already holds (an id), while scroll-up/mention-jump hand over an
    epoch-ms number. A cursor that resolves to nothing used to drop the
    ``Message.timestamp < ...`` condition entirely and answer with the newest
    page instead — "load more" then silently re-served the same 20 rows.
    """
    raw = (before or "").strip()
    if not raw:
        return None, None
    ts = _to_naive_utc(raw)
    if ts is not None:
        return None, ts
    return raw, None


async def _anchor(db: AsyncSession, group_id: str, message_id: str) -> datetime:
    stamp = await db.scalar(select(Message.timestamp).where(Message.group_id == group_id, Message.id == message_id))
    if stamp is None:
        raise HTTPException(status_code=400, detail="Unknown message cursor")
    return stamp


def _earlier(stamp: datetime, message_id: str | None):
    earlier = Message.timestamp < stamp
    if message_id is None:
        return earlier
    return or_(earlier, and_(Message.timestamp == stamp, Message.id < message_id))


def _query(group_id: str):
    return (
        select(Message)
        .where(Message.group_id == group_id)
        .options(selectinload(Message.attachments), selectinload(Message.sender))
    )


async def history_page(
    db: AsyncSession, group_id: str, before: str | None, limit: int, after: str | None = None
) -> list[MessageResponse]:
    if before is not None and after is not None:
        raise HTTPException(status_code=400, detail="Use one cursor direction")
    query = _query(group_id)
    cursor = after if after is not None else before
    if cursor is not None:
        message_id, stamp = _parse_before_cursor(cursor)
        if message_id is not None:
            stamp = await _anchor(db, group_id, message_id)
        if stamp is None:
            raise HTTPException(status_code=400, detail="Invalid message cursor")
        if after is None:
            query = query.where(_earlier(stamp, message_id))
        else:
            newer = Message.timestamp > stamp
            if message_id is not None:
                newer = or_(newer, and_(Message.timestamp == stamp, Message.id > message_id))
            query = query.where(newer)
    order = asc if after is not None else desc
    query = query.order_by(order(Message.timestamp), order(Message.id)).limit(limit)
    rows = (await db.scalars(query)).all()
    return [format_message_response(msg) for msg in (reversed(rows) if after is None else rows)]


async def history_around(
    db: AsyncSession, group_id: str, timestamp: str, before_limit: int, after_limit: int, message_id: str | None = None
) -> list[MessageResponse]:
    stamp = _to_naive_utc(timestamp)
    if stamp is None:
        raise HTTPException(status_code=400, detail="Invalid timestamp format")
    if message_id:
        stamp = await _anchor(db, group_id, message_id)
    query = _query(group_id)
    earlier = (
        query.where(_earlier(stamp, message_id)).order_by(desc(Message.timestamp), desc(Message.id)).limit(before_limit)
    )
    # Without an id, the first row at or after the legacy timestamp is the centre.
    # Include at most one centre row, even if many messages share its timestamp.
    following = Message.timestamp >= stamp
    if message_id:
        following = or_(Message.timestamp > stamp, and_(Message.timestamp == stamp, Message.id >= message_id))
    later = query.where(following).order_by(asc(Message.timestamp), asc(Message.id)).limit(after_limit + 1)
    previous = list(reversed((await db.scalars(earlier)).all())) if before_limit else []
    following_rows = (await db.scalars(later)).all()
    if not message_id and following_rows and utc_epoch_ms(following_rows[0].timestamp) != utc_epoch_ms(stamp):
        following_rows = following_rows[:after_limit]
    return [format_message_response(row) for row in [*previous, *following_rows]]
