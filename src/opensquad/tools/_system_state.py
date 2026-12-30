"""Process-lifetime state for the shell/job layer of the built-in tools.

Why this module exists
----------------------
``AgentBootPhases.register_builtin_tools`` hot-reloads built-in tool modules
with ``importlib.reload`` whenever plugins or ``config.json`` change
(``agent_boot_phases.py``). ``reload`` **reuses the same module object** and
re-runs the module body, so every module-level binding in ``tools/system.py``
is rebound. For immutable helpers that is harmless — for *state* it is fatal:

* ``_tool_call_ctx`` (a ``ContextVar``) was replaced by a **fresh object**. The
  token handed out by ``set_tool_call_context`` before the reload then belonged
  to the *previous* ContextVar, so the ``finally: reset_tool_call_context(token)``
  in ``_runner/_turn_loop.py`` raised
  ``ValueError: <Token ...> was created by a different ContextVar``. That
  exception escaped the tool loop and ``runner.py`` turned the whole turn into
  ``Task failed: <Token ...>``.
* ``_JOBS`` / ``_SESSIONS`` / ``_JOB_UI_META`` were rebound to **empty**
  containers. Live background jobs and persistent shells kept their own objects
  and threads, but the registry no longer knew them: ``check_job`` /
  ``stop_job`` / ``close_shell_session`` / ``abort_all_tool_processes`` silently
  lost every running entry, and the CMD panel relay went quiet. No error was
  raised anywhere.

Keeping the state here — in a module the boot phase never reloads — makes the
rebinding harmless: ``tools/system.py`` re-executes only its *imports*, so the
names point at the very same objects afterwards. Tokens stay valid and the
registries keep their entries.

Notes
-----
* This is a **leaf** module: it must not import from ``opensquad.tools.*``
  (importing ``Job`` / ``ShellSession`` here would create a cycle). The stores
  are therefore typed as ``Any`` on purpose — the concrete classes stay in
  ``tools/system.py``, and duck typing is what the callers use anyway.
* ``system.py`` only ever mutates these containers in place (``_JOBS[x] = ...``,
  ``del``, ``.pop``, ``.get``, ``.append``) — never reassigns them — which is
  exactly why sharing them by reference works.
"""

from __future__ import annotations

import contextvars
import threading
from typing import Any

__all__ = [
    "_ACTIVE_TOOL_CTX_STACK",
    "_ACTIVE_TOOL_LOCK",
    "_JOBS",
    "_JOB_UI_META",
    "_JOB_UI_META_LOCK",
    "_SESSIONS",
    "_tool_call_ctx",
]

# --- Tool-call UI context (set by runner / tool_turn_executor around registry.call) ---

_tool_call_ctx: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "opensquad_tool_call_ctx", default=None
)

# Cross-thread fallback: ContextVar copy_context can miss in some executor paths;
# a process-wide stack works because tool turns execute one call at a time.
_ACTIVE_TOOL_CTX_STACK: list[dict[str, str]] = []
_ACTIVE_TOOL_LOCK = threading.Lock()

# job_id -> {call_id, sid, command} for abort / late status emits / check_job UI relay
_JOB_UI_META: dict[str, dict[str, str]] = {}
_JOB_UI_META_LOCK = threading.Lock()

# Live background jobs / persistent shell sessions, keyed by id.
_JOBS: dict[str, Any] = {}
_SESSIONS: dict[str, Any] = {}
