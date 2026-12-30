"""Notes: the user's own scratchpad, addressable by scope.

Different from the ``quick_note`` plugin, which is an agent-private note list
under its own project root. These notes belong to the OPERATOR and are keyed by
where they were written:

    scope="user"          the global pad (default)
    scope="agent:<id>"    attached to one agent row in the contact rail
    scope="group:<id>"    attached to one group row

The same file backs both the agent tool (``notes__*``) and the REST routes the
drawer UI uses, so a note the user taps in the rail is visible to the agent and
vice versa.

Storage is a single JSON file per workspace, rewritten atomically. Notes are
small and infrequent; there is no index to keep in sync.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from datetime import datetime
from typing import Any

_LOCK = threading.Lock()
MAX_CONTENT = 4000
# A note is a thought, not a gallery: cap attachments so one paste spree cannot
# bloat the JSON and the page.
MAX_IMAGES = 8
# Extensions the upload endpoint can produce. Anything else is dropped rather
# than stored: the value ends up in an <img src>, and a made-up path (or a
# `..` traversal) must never reach the browser.
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _path() -> str:
    from opensquad.system_config import syscfg

    return os.path.join(syscfg.workspace_data_dir("notes"), "notes.json")


def _load() -> list[dict]:
    path = _path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [n for n in data if isinstance(n, dict)]


def _save(notes: list[dict]) -> None:
    """Atomic write: a torn file would lose every note at once."""
    path = _path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(notes, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _norm_scope(scope: str | None) -> str:
    s = (scope or "").strip()
    return s or "user"


def _norm_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [t.strip() for t in raw.replace(";", ",").split(",") if t.strip()]
    if isinstance(raw, (list, tuple, set)):
        return [str(t).strip() for t in raw if str(t).strip()]
    s = str(raw).strip()
    return [s] if s else []


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _norm_images(raw: Any) -> list[str]:
    """Keep only /uploads/<flat image file> references, at most MAX_IMAGES.

    Chat uploads return ``/uploads/ab12cd34.png``; a bare filename is accepted
    too. Anything else is dropped: absolute disk paths, remote URLs, other
    directories and traversal. These strings are rendered as <img src>, so a
    value that merely *ends* in ".png" must not be trusted (a remote URL would
    be rewritten into a bogus local path by a leaf-only check).
    """
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    out: list[str] = []
    for item in items:
        text = str(item or "").strip().replace("\\", "/")
        # Remote URLs fail the prefix rules below, so no scheme check needed.
        if not text:
            continue
        if text.startswith("/uploads/"):
            leaf = text[len("/uploads/") :]
        elif text.startswith("uploads/"):
            leaf = text[len("uploads/") :]
        elif "/" not in text:
            leaf = text
        else:
            continue
        if not leaf or "/" in leaf or ".." in leaf:
            continue
        if os.path.splitext(leaf)[1].lower() not in _IMAGE_EXTS:
            continue
        url = f"/uploads/{leaf}"
        if url not in out:
            out.append(url)
        if len(out) >= MAX_IMAGES:
            break
    return out


def create_note(content: str, scope: str = "user", tags: Any = None, done: bool = False, images: Any = None) -> dict:
    text = (content or "").strip()
    shots = _norm_images(images)
    # A screenshot with no caption is a legitimate note ("记一下这个界面").
    if not text and not shots:
        return {"success": False, "error": "content 或 images 至少填一个"}
    if len(text) > MAX_CONTENT:
        text = text[:MAX_CONTENT]
    note = {
        "id": uuid.uuid4().hex[:10],
        "content": text,
        "scope": _norm_scope(scope),
        "tags": _norm_tags(tags),
        "images": shots,
        "done": bool(done),
        "created_at": _now(),
        "updated_at": _now(),
    }
    with _LOCK:
        notes = _load()
        notes.insert(0, note)
        _save(notes)
    return {"success": True, "note": note}


def list_notes(scope: str = "", limit: int = 50, include_done: bool = True, tag: str = "") -> dict:
    limit = max(1, min(int(limit or 50), 200))
    with _LOCK:
        notes = _load()
    want = (scope or "").strip()
    if want:
        notes = [n for n in notes if n.get("scope") == want]
    if tag:
        notes = [n for n in notes if tag in (n.get("tags") or [])]
    if not include_done:
        notes = [n for n in notes if not n.get("done")]
    notes.sort(key=lambda n: str(n.get("updated_at") or n.get("created_at") or ""), reverse=True)
    return {"success": True, "total": len(notes), "notes": notes[:limit]}


def search_notes(query: str, scope: str = "", limit: int = 20) -> dict:
    q = (query or "").strip().lower()
    if not q:
        return {"success": False, "error": "query 不能为空"}
    limit = max(1, min(int(limit or 20), 100))
    with _LOCK:
        notes = _load()
    want = (scope or "").strip()
    if want:
        notes = [n for n in notes if n.get("scope") == want]
    hits = [
        n
        for n in notes
        if q in str(n.get("content") or "").lower() or any(q in str(t).lower() for t in (n.get("tags") or []))
    ]
    return {"success": True, "total": len(hits), "notes": hits[:limit]}


def update_note(
    note_id: str, content: str | None = None, done: bool | None = None, tags: Any = None, images: Any = None
) -> dict:
    nid = (note_id or "").strip()
    if not nid:
        return {"success": False, "error": "note_id 不能为空"}
    with _LOCK:
        notes = _load()
        target = next((n for n in notes if n.get("id") == nid), None)
        if target is None:
            return {"success": False, "error": f"便签 {nid} 不存在"}
        if images is not None:
            target["images"] = _norm_images(images)
        if content is not None:
            text = content.strip()
            # Empty text is fine as long as the note still carries an image;
            # otherwise the row would become invisible and un-deletable.
            if not text and not (target.get("images") or []):
                return {"success": False, "error": "content 或 images 至少填一个"}
            target["content"] = text[:MAX_CONTENT]
        if done is not None:
            target["done"] = bool(done)
        if tags is not None:
            target["tags"] = _norm_tags(tags)
        target["updated_at"] = _now()
        _save(notes)
        updated = dict(target)
    return {"success": True, "note": updated}


def delete_note(note_id: str) -> dict:
    nid = (note_id or "").strip()
    if not nid:
        return {"success": False, "error": "note_id 不能为空"}
    with _LOCK:
        notes = _load()
        kept = [n for n in notes if n.get("id") != nid]
        if len(kept) == len(notes):
            return {"success": False, "error": f"便签 {nid} 不存在"}
        _save(kept)
    return {"success": True, "id": nid}


# ── tool surface ────────────────────────────────────────────────────────────
# Names carry the noun on purpose: a bare `list` / `search` would collide with
# other namespaces on bare-name lookup (see registry bare-name priority).


def add_note(content: str, scope: str = "user", tags: Any = None, images: Any = None) -> dict:
    """Add a note to the operator's pad.

    Args:
        content: What to remember (may be empty when images are attached).
        scope: "user" (global, default), "agent:<agent_id>" or "group:<group_id>".
        tags: Comma-separated string or list.
        images: /uploads/<file> URLs (or filenames) to attach, max 8.
    """
    try:
        return create_note(content=content, scope=scope, tags=tags, images=images)
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def list_notes_recent(scope: str = "", limit: int = 50, include_done: bool = True) -> dict:
    """List recent notes, newest first.

    Args:
        scope: Filter by scope. Empty = every scope.
        limit: Max notes (default 50, max 200).
        include_done: Include completed ones (default true).
    """
    try:
        return list_notes(scope=scope, limit=limit, include_done=include_done)
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def search_notes_by_keyword(query: str, scope: str = "", limit: int = 20) -> dict:
    """Keyword search across note content and tags.

    Args:
        query: Substring to look for (Chinese and English both work).
        scope: Filter by scope. Empty = every scope.
        limit: Max hits (default 20, max 100).
    """
    try:
        return search_notes(query=query, scope=scope, limit=limit)
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def update_note_fields(
    note_id: str, content: str = "", done: bool | None = None, tags: Any = None, images: Any = None
) -> dict:
    """Edit a note, or tick it off with done=true.

    Args:
        note_id: Id from list_notes_recent.
        content: New text (empty = leave unchanged).
        done: Mark done / undone.
        tags: Replacement tag list.
        images: Replacement image list (empty list clears the attachments).
    """
    try:
        return update_note(
            note_id=note_id,
            content=(content or None),
            done=done,
            tags=tags,
            images=images,
        )
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def remove_note(note_id: str) -> dict:
    """Delete a note permanently."""
    try:
        return delete_note(note_id)
    except Exception as exc:
        return {"success": False, "error": str(exc)}
