"""Keep multiline prompts together without splitting legacy one-line history."""

from __future__ import annotations

import json
import os
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile

from opensquad.distributed_lock import LockTimeoutError, SessionLock


def _history_limit() -> int:
    try:
        return max(0, min(500, int(os.environ.get("OPENSQUAD_CLI_HISTORY_LIMIT", "500"))))
    except ValueError:
        return 500


LIMIT = _history_limit()
_PREFIX = "@opensquad-json "
# One writer per CLI process preserves submission order. A normal process
# exit drains submitted jobs, even when the user quits right after Enter.
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tui-history")
_last_write: Future[None] | None = None


def _encode(value: str) -> str:
    if "\n" in value or "\r" in value or value.startswith(_PREFIX):
        return _PREFIX + json.dumps(value, ensure_ascii=False)
    return value


def _decode(line: str) -> str:
    if line.startswith(_PREFIX):
        try:
            value = json.loads(line[len(_PREFIX) :])
            if isinstance(value, str):
                return value
        except ValueError:
            pass
    return line


def _read_history(path: str) -> list[str]:
    if not LIMIT:
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return [_decode(line.rstrip("\n")) for line in deque(f, maxlen=LIMIT) if line.strip()]
    except FileNotFoundError:
        return []


def read_history(path: str) -> list[str]:
    """Load on startup or explicit reload, after any earlier local submissions."""
    if _last_write is not None:
        _last_write.result()
    try:
        return _read_history(path)
    except OSError:
        return []


def record_history(path: str, value: str) -> None:
    """Keep file locking and the atomic rewrite off the Textual event loop."""
    global _last_write
    if not LIMIT:
        return
    _last_write = _writer.submit(append_history, path, value)


def append_history(path: str, value: str) -> None:
    """Append to the latest disk history, never another terminal's stale copy."""
    if not LIMIT:
        return
    target = Path(path)
    try:
        with SessionLock(target.name, lock_dir=str(target.parent), timeout=1.0):
            entries = _read_history(path)
            if not entries or entries[-1] != value:
                entries.append(value)
                write_history(path, entries)
    except (LockTimeoutError, OSError):
        # Read-only or busy profile. The current terminal keeps its local copy.
        pass


def write_history(path: str, entries: list[str]) -> None:
    """Best effort. An interrupted write should not truncate older entries."""
    if not LIMIT:
        return
    tmp: Path | None = None
    try:
        folder = Path(path).parent
        folder.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", dir=folder, encoding="utf-8", delete=False) as f:
            tmp = Path(f.name)
            for entry in entries[-LIMIT:]:
                f.write(_encode(entry) + "\n")
        os.replace(tmp, path)
    except (OSError, UnicodeError):
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
