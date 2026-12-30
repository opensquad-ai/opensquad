"""Regression lock: the built-in tool hot-reload must refresh CODE, keep STATE.

Why this exists
---------------
``AgentBootPhases.register_builtin_tools`` reloads every already-imported
built-in tool module whenever ``config.json`` or the plugin set changes. It used
to call ``importlib.reload`` directly. ``reload`` re-executes the module body
**in the module's existing namespace dict**, so every module-level binding is
rebound — and for a tool module that also owns process-lifetime state that is
silent data loss. Reproduced on this tree, one re-registration produced:

  * a **fresh ``_tool_call_ctx`` ContextVar**, so the token held by
    ``_runner/_turn_loop.py`` no longer belonged to it and the tool loop's
    ``finally: reset_tool_call_context(token)`` raised
    ``ValueError: <Token ...> was created by a different ContextVar``. The runner
    caught that and the user saw ``Task failed: <Token ...>`` — the reported bug.
  * empty ``_JOBS`` / ``_SESSIONS`` registries → live jobs and persistent shells
    orphaned, with no error anywhere.
  * boot-injected ``delegate._chat_api_cfg`` / ``_tool_registry`` / ``_parent_sid``,
    ``long_memory._memory_manager``, ``scheduled_tasks._agent_id`` → reset to their
    empty defaults, so those tools dead-ended after any config change.

The fix has two halves, and each is locked here:

  R1 (behaviour)  ``opensquad.tools.system`` keeps its process state across a real
                  re-registration: the ContextVar is the *same object*, a token
                  taken before the reload still resets, and the job/shell
                  registries keep their identity and contents.
  R2 (behaviour)  every module that declares ``__reload_preserve__`` keeps those
                  bindings across a re-registration, while non-declared constants
                  are still refreshed from disk.
  R3 (AST)        ``agent_boot_phases`` never calls ``importlib.reload`` directly
                  outside the preserving helper — the naive call is what caused
                  this class of bug.
  R4 (AST)        ``tools/system.py`` owns no process state itself; the state
                  lives in the leaf module ``tools/_system_state.py``, which
                  imports no project module (so nothing can reload it away).
"""

from __future__ import annotations

import ast
import contextlib
import importlib
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_BOOT_PHASES_PY = _REPO / "src" / "opensquad" / "agent_boot_phases.py"
_SYSTEM_PY = _REPO / "src" / "opensquad" / "tools" / "system.py"
_STATE_PY = _REPO / "src" / "opensquad" / "tools" / "_system_state.py"

# The bindings that must survive a reload of ``tools/system.py``. They used to be
# module-level names in system.py; they now live in the leaf state module.
_SYSTEM_STATE_NAMES = (
    "_JOBS",
    "_SESSIONS",
    "_JOB_UI_META",
    "_ACTIVE_TOOL_CTX_STACK",
    "_ACTIVE_TOOL_LOCK",
    "_JOB_UI_META_LOCK",
    "_tool_call_ctx",
)

# Modules whose state is injected once at boot and never re-applied.
_DECLARING_MODULES = {
    "opensquad.tools.delegate": "delegate_task",
    "opensquad.tools.long_memory": "long_memory",
    "opensquad.tools.scheduled_tasks": "scheduled_tasks",
    "opensquad.tools.im": "im",
}


class _DummyRegistry:
    def register(self, *args, **kwargs):
        pass

    def register_lazy(self, *args, **kwargs):
        pass


def _re_register(tmp_path: Path, tool_name: str) -> None:
    """Drive the real re-registration path (the one config changes trigger)."""
    from opensquad.agents_boot import register_builtin_tools_sync

    register_builtin_tools_sync({"tools": [tool_name]}, _DummyRegistry(), str(tmp_path / "agent"))


# ---------------------------------------------------------------------------
# R1 — the reported crash, end to end
# ---------------------------------------------------------------------------


def test_tool_call_context_token_survives_builtin_reload(tmp_path):
    """The exact failure: set → reload → reset used to raise ValueError."""
    from opensquad.tools import _system_state
    from opensquad.tools import system as system_mod

    system_mod._JOBS["probe-job"] = "JOB"
    system_mod._SESSIONS["probe-shell"] = "SHELL"
    token = system_mod.set_tool_call_context(sid="sid", call_id="cid", tool_name="probe")
    reset_done = False
    try:
        _re_register(tmp_path, "system")

        assert system_mod._tool_call_ctx is _system_state._tool_call_ctx, (
            "reload replaced the tool-call ContextVar — the token below belongs to "
            "the old one and reset() will raise 'was created by a different ContextVar'"
        )
        assert system_mod._JOBS is _system_state._JOBS, "job registry was replaced"
        assert system_mod._SESSIONS is _system_state._SESSIONS, "shell registry was replaced"
        assert system_mod._JOBS["probe-job"] == "JOB", "running job lost across reload"
        assert system_mod._SESSIONS["probe-shell"] == "SHELL", "live shell lost across reload"

        system_mod.reset_tool_call_context(token)
        reset_done = True
    finally:
        if not reset_done:
            with contextlib.suppress(Exception):
                system_mod.reset_tool_call_context(token)
        system_mod._JOBS.pop("probe-job", None)
        system_mod._SESSIONS.pop("probe-shell", None)


# ---------------------------------------------------------------------------
# R2 — declared state survives; undeclared constants are still refreshed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("module_path", "tool_name"), sorted(_DECLARING_MODULES.items()))
def test_declared_state_survives_builtin_reload(tmp_path, module_path, tool_name):
    module = importlib.import_module(module_path)
    declared = getattr(module, "__reload_preserve__", None)
    assert declared, (
        f"{module_path} owns boot-injected state but no longer declares it in "
        "__reload_preserve__ — a config change will reset it to its empty default"
    )

    originals = {name: getattr(module, name, None) for name in declared}
    sentinels = {name: object() for name in declared}
    for name, sentinel in sentinels.items():
        setattr(module, name, sentinel)
    try:
        _re_register(tmp_path, tool_name)
        for name, sentinel in sentinels.items():
            assert getattr(module, name) is sentinel, (
                f"{module_path}.{name} was reset by the hot reload — it is declared in "
                "__reload_preserve__ but the reload did not restore it"
            )
    finally:
        # ``importlib.reload`` reuses the module object, so restoring the
        # originals here also cleans up for the rest of the session.
        for name, original in originals.items():
            setattr(module, name, original)


def test_reload_still_refreshes_undeclared_constants(tmp_path):
    """Only *declared* state is carried over — code and constants come from disk."""
    from opensquad.tools import im as im_mod

    original = im_mod._DUPLICATE_WINDOW_S
    im_mod._DUPLICATE_WINDOW_S = 999.0
    try:
        _re_register(tmp_path, "im")
        assert original == im_mod._DUPLICATE_WINDOW_S, (
            "a plain module-level constant was preserved across the reload — the "
            "preserve list is leaking beyond __reload_preserve__"
        )
    finally:
        im_mod._DUPLICATE_WINDOW_S = original


# ---------------------------------------------------------------------------
# R3 — no naive importlib.reload in the boot phase
# ---------------------------------------------------------------------------


def test_boot_phases_never_reloads_naively():
    tree = ast.parse(_BOOT_PHASES_PY.read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "reload"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "importlib"
    ]
    assert len(calls) == 1, (
        f"expected exactly one importlib.reload call (inside _reload_preserving_state), "
        f"found {len(calls)} — a bare reload re-executes module bodies and drops their state"
    )

    helper = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_reload_preserving_state"),
        None,
    )
    assert helper is not None, "_reload_preserving_state helper is gone"
    assert helper.lineno <= calls[0].lineno <= (helper.end_lineno or helper.lineno), (
        "the only reload call sits outside _reload_preserving_state — the state-preserving wrapper was bypassed"
    )
    assert "__reload_preserve__" in _BOOT_PHASES_PY.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# R4 — the state module is a leaf, and system.py no longer owns that state
# ---------------------------------------------------------------------------


def test_system_module_owns_no_process_state():
    tree = ast.parse(_SYSTEM_PY.read_text(encoding="utf-8"))
    assigned: set[str] = set()
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = [t for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
        assigned |= {t.id for t in targets}

    offenders = sorted(set(_SYSTEM_STATE_NAMES) & assigned)
    assert not offenders, (
        f"tools/system.py defines process state at module level: {offenders}. It must "
        "import it from tools._system_state instead, or a reload of system.py rebinds "
        "it to a fresh object and invalidates live ContextVar tokens / registries."
    )

    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "opensquad.tools._system_state"
        for alias in node.names
    }
    missing = sorted(set(_SYSTEM_STATE_NAMES) - imported)
    assert not missing, f"tools/system.py no longer imports {missing} from tools._system_state"


def test_system_state_module_is_a_leaf():
    """It must import nothing from the project — nothing may reload it away."""
    tree = ast.parse(_STATE_PY.read_text(encoding="utf-8"))
    project_imports = [
        f"{_STATE_PY.name}:{node.lineno}"
        for node in ast.walk(tree)
        if (isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "opensquad")
        or (isinstance(node, ast.Import) and any(a.name.split(".")[0] == "opensquad" for a in node.names))
    ]
    assert not project_imports, (
        f"tools/_system_state.py imports project modules at {project_imports}; it must stay a "
        "leaf or importing system.py could drag in (and get tied to) reloadable code"
    )
