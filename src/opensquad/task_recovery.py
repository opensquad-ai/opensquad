"""Resume unfinished sessions on boot, or report that the agent is online."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
import uuid
from typing import Any, Callable

from opensquad.task_checkpoint import build_recovery_prompt, mark_checkpoint_queued, read_checkpoint, read_checkpoints

logger = logging.getLogger(__name__)
_RECOVERY_LOCK = threading.Lock()
_BOOT_ID = uuid.uuid4().hex

#: A checkpoint older than this is not "the task you were doing" any more.
MAX_RECOVERY_AGE_S = 7 * 24 * 3600

#: The source tag the recovery message carries (visible in logs / session provenance).
RECOVERY_SOURCE = "task_recovery"

#: The source tag of the "I'm up, nothing to resume" boot note.
BOOT_ONLINE_SOURCE = "boot_online"


def recovery_disabled() -> bool:
    """``OPENSQUAD_NO_TASK_RECOVERY=1`` opts out — used by test suites and clean starts."""
    return str(os.environ.get("OPENSQUAD_NO_TASK_RECOVERY") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _pending(agent_dir: str, now: float | None) -> list[dict[str, Any]]:
    if not agent_dir:
        return []
    at = time.time() if now is None else now
    pending = []
    for record in read_checkpoints(agent_dir):
        queued_by = record.get("queued_by")
        if record.get("active") is not True and (not queued_by or queued_by == _BOOT_ID):
            continue
        try:
            age = at - float(record.get("ts") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(age) and age <= MAX_RECOVERY_AGE_S:
            pending.append(record)
    return pending


def pending_checkpoint(agent_dir: str, *, now: float | None = None) -> dict[str, Any] | None:
    """The most recent session eligible for recovery, if any."""
    return next(iter(_pending(agent_dir, now)), None)


def recovery_message(checkpoint: dict[str, Any]) -> str:
    """The prompt injected at boot (kept separate so tests can assert on it)."""
    return build_recovery_prompt(checkpoint)


def recover_pending_task(agent_dir: str, *, push: Callable[..., Any], now: float | None = None) -> bool:
    """Offer each unfinished session to the hub independently. Failed handoffs remain resumable."""
    if recovery_disabled():
        return False
    delivered = False
    with _RECOVERY_LOCK:
        for checkpoint in _pending(agent_dir, now):
            original_sid = str(checkpoint.get("session_id") or "")
            sid = original_sid.strip() or _report_session_id()
            try:
                if read_checkpoint(agent_dir, original_sid) != checkpoint:
                    continue
                accepted = push(recovery_message(checkpoint), source=RECOVERY_SOURCE, session_id=sid)
                if accepted is False:
                    logger.warning("[Recovery] Queue rejected session %s", sid)
                    continue
                delivered = True
                mark_checkpoint_queued(agent_dir, checkpoint, _BOOT_ID, sid)
                logger.info("[Recovery] Resumed session %s", sid)
            except Exception:
                logger.exception("[Recovery] Could not resume session %s", sid)
    return delivered


# ---------------------------------------------------------------------------
# Boot online — the always-on report
# ---------------------------------------------------------------------------


def boot_online_message(agent_name: str = "") -> str:
    """The note pushed when the agent comes up with nothing to resume."""
    who = (agent_name or "").strip() or "the agent"
    return (
        f"[BOOT_ONLINE] {who} just finished starting up and is online. "
        "No unfinished task was found, so there is nothing to resume. "
        "Report in to the user briefly (one or two sentences): confirm you are up and ready, "
        "and ask what they would like you to do."
    )


def _report_session_id() -> str:
    """Where the no-task boot note belongs: the agent's primary ingress session."""
    try:
        from opensquad.ingress_policy import resolve_primary_session_id

        return resolve_primary_session_id() or ""
    except Exception:  # noqa: BLE001 - a boot convenience must never break the boot
        return ""


def boot_online(agent_dir: str, *, push: Callable[..., Any], agent_name: str = "", now: float | None = None) -> str:
    """Resume unfinished sessions, or post one online message when none need attention.

    Same channel as ``[RECOVERY_MODE]`` — a normal input, visible in the session:

    * an unfinished task was recorded → resume it (``recover_pending_task``),
      delivered into the recorded session;
    * nothing to resume → a ``[BOOT_ONLINE]`` note asking the agent to report in.

    Returns ``"off"`` (opt-out env var set), ``"recovery"`` or ``"online"``. Never raises:
    a boot convenience must not stop the agent from coming up.
    """
    if recovery_disabled():
        return "off"
    if recover_pending_task(agent_dir, push=push, now=now):
        return "recovery"
    if pending_checkpoint(agent_dir, now=now):
        return "off"  # Queue unavailable. Do not claim there is nothing to resume.
    sid = _report_session_id()
    try:
        push(boot_online_message(agent_name), source=BOOT_ONLINE_SOURCE, session_id=sid)
    except Exception as exc:  # noqa: BLE001 - see docstring
        logger.error("[Recovery] could not hand the boot-online note to the agent: %s", exc)
        return "off"
    logger.info("[Recovery] boot-online note injected (session=%s)", sid or "-")
    return "online"
