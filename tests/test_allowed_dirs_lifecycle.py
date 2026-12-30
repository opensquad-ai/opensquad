"""Regression lock: the allowed-dir whitelist has two lifecycles, kept apart.

Why this exists
---------------
Every ``config.json`` hot-reload and every plugin reload calls
``register_builtin_tools`` → ``_configure_filesystem_module`` →
``filesystem.set_allowed_dirs``. That call used to **replace** the whole
whitelist with the config-derived set. It therefore silently dropped the folder
a user had just picked in the chat UI: ``set_session_cwd`` is that pick's only
home (nothing persists it to config.json), so after any unrelated config edit
every *other* context — a sibling pane, a scheduled task, a serial turn — got
``Path outside project root`` for a folder the user had explicitly opened.

Measured on this tree before the fix: pick ``C:\\tmp`` → one config change →
the directory was no longer in ``_EXTRA_ALLOWED_DIRS``.

The fix splits the two sources instead of picking one semantics for both
(``path_utils.resolve_allowed_dirs``):

* **config-derived** dirs are replaced — removing one from config.json must
  revoke access, so a blanket "merge everything" is wrong: it would make the
  removal a no-op and let the write surface only ever grow.
* **session picks** are unioned in — they have no durable copy, so a re-apply
  must not drop them.

These tests pin both halves plus the fact that the two ``_EXTRA_ALLOWED_DIRS``
copies (``tools/filesystem`` and ``utils/path_utils``) never diverge.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from opensquad.tools import filesystem  # noqa: E402
from opensquad.utils import path_utils  # noqa: E402


def _norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _two_dirs(tmp_path: Path) -> tuple[Path, Path]:
    a = tmp_path / "projA"
    b = tmp_path / "projB"
    for d in (a, b):
        d.mkdir()
    return a, b


@pytest.fixture(autouse=True)
def _isolate_whitelist_state():
    """Restore both whitelist copies and the session map around each test."""
    saved_fs = list(filesystem._EXTRA_ALLOWED_DIRS)
    saved_pu = list(path_utils._EXTRA_ALLOWED_DIRS)
    saved_sessions = dict(path_utils._SESSION_CWD_BY_SID)
    filesystem._EXTRA_ALLOWED_DIRS = []
    path_utils._EXTRA_ALLOWED_DIRS = []
    path_utils._SESSION_CWD_BY_SID.clear()
    try:
        yield
    finally:
        filesystem._EXTRA_ALLOWED_DIRS = saved_fs
        path_utils._EXTRA_ALLOWED_DIRS = saved_pu
        path_utils._SESSION_CWD_BY_SID.clear()
        path_utils._SESSION_CWD_BY_SID.update(saved_sessions)


# ---------------------------------------------------------------------------
# The fix — a session pick is not a config dir
# ---------------------------------------------------------------------------


def test_a_ui_pick_survives_a_config_reapply(tmp_path):
    """The reported bug: a config re-apply dropped the folder the user picked."""
    a, b = _two_dirs(tmp_path)
    filesystem.set_allowed_dirs([str(a)])  # config knows only A
    filesystem.set_session_cwd(str(b), session_id="sid-1")  # user picks B
    assert _norm(b) in filesystem._EXTRA_ALLOWED_DIRS

    filesystem.set_allowed_dirs([str(a)])  # unrelated config re-apply

    assert _norm(b) in filesystem._EXTRA_ALLOWED_DIRS, (
        "the UI-picked directory lost its whitelist entry on a config re-apply — "
        "a sibling pane / scheduled task will now get 'Path outside project root'"
    )
    assert _norm(a) in filesystem._EXTRA_ALLOWED_DIRS


def test_clearing_the_pick_drops_it_on_the_next_reapply(tmp_path):
    """The union is not a leak: the pick goes away with its session."""
    _, b = _two_dirs(tmp_path)
    filesystem.set_allowed_dirs([])
    filesystem.set_session_cwd(str(b), session_id="sid-1")
    assert _norm(b) in filesystem._EXTRA_ALLOWED_DIRS

    path_utils.clear_session_cwd_for("sid-1")
    filesystem.set_allowed_dirs([])

    assert _norm(b) not in filesystem._EXTRA_ALLOWED_DIRS, (
        "a forgotten session's directory stayed in the whitelist — the union is retaining state that no longer exists"
    )


# ---------------------------------------------------------------------------
# The half that must NOT regress — config removal still revokes
# ---------------------------------------------------------------------------


def test_a_config_removal_revokes_access(tmp_path):
    """Replace semantics for config dirs is the reason not to merge everything."""
    a, b = _two_dirs(tmp_path)
    filesystem.set_allowed_dirs([str(a), str(b)])
    assert _norm(b) in filesystem._EXTRA_ALLOWED_DIRS

    filesystem.set_allowed_dirs([str(a)])  # B removed from config.json

    assert _norm(b) not in filesystem._EXTRA_ALLOWED_DIRS, (
        "a directory removed from config.json kept its whitelist entry — the "
        "whitelist is only ever growing, which defeats the write gate"
    )
    assert _norm(b) not in path_utils._EXTRA_ALLOWED_DIRS


# ---------------------------------------------------------------------------
# The two copies must agree
# ---------------------------------------------------------------------------


def test_both_whitelist_copies_agree_after_a_pick(tmp_path):
    a, b = _two_dirs(tmp_path)
    filesystem.set_allowed_dirs([str(a)])
    filesystem.set_session_cwd(str(b), session_id="sid-1")

    assert _norm(b) in path_utils._EXTRA_ALLOWED_DIRS, (
        "path_utils' copy missed the session pick — terminal_session / "
        "security.sandbox read that one and would reject the path"
    )
    assert set(filesystem._EXTRA_ALLOWED_DIRS) == set(path_utils._EXTRA_ALLOWED_DIRS)


def test_add_allowed_dir_updates_the_unified_copy(tmp_path, monkeypatch):
    """``add_allowed_dir`` used to update only its own copy."""
    a, c = _two_dirs(tmp_path)
    monkeypatch.setattr(filesystem, "_CONFIG_PATH", None)  # nothing to persist to
    filesystem.set_allowed_dirs([str(a)])

    filesystem.add_allowed_dir(str(c))

    assert _norm(c) in filesystem._EXTRA_ALLOWED_DIRS
    assert _norm(c) in path_utils._EXTRA_ALLOWED_DIRS, "add_allowed_dir left path_utils' whitelist stale"


# ---------------------------------------------------------------------------
# End to end through the real re-registration path
# ---------------------------------------------------------------------------


def test_a_pick_survives_a_real_re_registration(tmp_path):
    """The actual trigger: reload + re-configure via register_builtin_tools_sync."""
    from opensquad.agents_boot import register_builtin_tools_sync

    class _DummyRegistry:
        def register(self, *args, **kwargs):
            pass

        def register_lazy(self, *args, **kwargs):
            pass

    picked = tmp_path / "picked"
    picked.mkdir()
    filesystem.set_session_cwd(str(picked), session_id="sid-e2e")
    assert _norm(picked) in filesystem._EXTRA_ALLOWED_DIRS

    register_builtin_tools_sync({"tools": ["filesystem"]}, _DummyRegistry(), str(tmp_path / "agent"))

    assert _norm(picked) in filesystem._EXTRA_ALLOWED_DIRS, (
        "a real re-registration (what every config change triggers) dropped the session pick"
    )
    assert _norm(picked) in path_utils._EXTRA_ALLOWED_DIRS
