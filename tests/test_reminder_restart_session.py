"""A restart reminder must wake the session it was registered from.

Reported from the live app (2026-10-11): the agent registered a restart-gated
reminder (``reminder.set_on_next_restart``), the process restarted, and the
reminder's self-check ran — but in a *different* session than the user was
watching, so the main conversation showed nothing happening.  The stored task
carried no ``session_id``, so delivery fell to the external-ingress policy
("agent" reminders bind the primary session), which is not necessarily the
conversation the work belonged to.

The fix: capture the calling session when the reminder is registered and deliver
it straight back into that session at boot.  Legacy tasks with no recorded
session keep the old primary-session path.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from opensquad.plugin_api import Context  # noqa: E402
from plugins.reminder.plugin import ReminderPlugin  # noqa: E402

REGISTERING_SESSION = "20261010_171756_fk84"


class _ImmediateLoop:
    """Runs the scheduled callback inline so the test can assert synchronously."""

    def call_soon_threadsafe(self, fn, *args):
        fn(*args)

    def is_closed(self):
        return False


class _Hub:
    def __init__(self):
        self.pushes: list[tuple[str, dict]] = []

    def push(self, content, **kwargs):
        self.pushes.append((content, kwargs))


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    p = ReminderPlugin(Context(agent_id="a1", data_dir=str(tmp_path)))
    p._data_file = str(tmp_path / "a1_reminders.json")
    p._loop = _ImmediateLoop()
    # The tool must not create a real hub or importer.
    import opensquad.input_hub as ih

    hub = _Hub()
    monkeypatch.setattr(ih, "get_input_hub", lambda: hub)
    return p, hub


def test_the_registering_session_is_recorded(plugin, monkeypatch):
    p, _hub = plugin
    import opensquad.utils.path_utils as pu

    monkeypatch.setattr(pu, "current_session_id", lambda: REGISTERING_SESSION)

    result = p.set_on_next_restart(message="Continue the previous task")
    assert result["success"] is True

    stored = json.loads(Path(p._data_file).read_text(encoding="utf-8"))
    assert stored["next_restart"][0]["session_id"] == REGISTERING_SESSION


def test_the_reminder_wakes_that_same_session(plugin):
    p, hub = plugin
    # Simulate the persisted state a previous process left behind.
    Path(p._data_file).write_text(
        json.dumps(
            {
                "reminders": {},
                "next_restart": [
                    {
                        "message": "Continue the previous task",
                        "target_type": "agent",
                        "target_id": "",
                        "session_id": REGISTERING_SESSION,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    p._load_persisted()

    assert len(hub.pushes) == 1
    text, kwargs = hub.pushes[0]
    assert "Continue the previous task" in text
    assert kwargs["session_id"] == REGISTERING_SESSION
    # …and it is cleared so it fires once.
    stored = json.loads(Path(p._data_file).read_text(encoding="utf-8"))
    assert stored["next_restart"] == []


def test_a_legacy_session_less_reminder_still_wakes_the_agent(plugin, monkeypatch):
    p, hub = plugin
    Path(p._data_file).write_text(
        json.dumps(
            {
                "reminders": {},
                "next_restart": [{"message": "old task", "target_type": "agent", "target_id": ""}],
            }
        ),
        encoding="utf-8",
    )
    routed: list[str] = []
    import opensquad.ingress_policy as ingress

    monkeypatch.setattr(
        ingress,
        "push_ingress",
        lambda content, **kw: routed.append(content) or "primary",
    )

    p._load_persisted()

    # No session recorded → the legacy external-ingress path, not a session push.
    assert hub.pushes == []
    assert len(routed) == 1 and "old task" in routed[0]
