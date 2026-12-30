"""A finished background job must reach the agent — working or idle.

The ``job_status`` event only reaches the UI, so a background command could
finish and nobody would ever hear about it: the agent's turn had ended, it was
sitting idle, and the result it had asked for never came back. The agent had
only one way out — poll ``check_job`` — which is a busy-wait that costs a
model round-trip per attempt.

The rule (2026-11-01): when a job finishes, the result is pushed to the agent
that started it, whatever it is doing. The ORDINARY queue is used, so a
running turn finishes first and picks the notification up afterwards — a long
job never interrupts work in progress.
"""

from __future__ import annotations

import time

import pytest

from opensquad.tools import system as system_tools
from opensquad.tools.system import Job


class _FakeHub:
    def __init__(self) -> None:
        self.pushed: list[dict] = []
        self.urgent: list[dict] = []

    def push(self, content, source="web", session_id="", **kw):
        self.pushed.append({"content": content, "source": source, "session_id": session_id, **kw})

    def push_urgent(self, content, **kw):
        self.urgent.append({"content": content, **kw})


@pytest.fixture()
def hub(monkeypatch):
    from opensquad import input_hub as hub_mod

    fake = _FakeHub()
    monkeypatch.setattr(hub_mod, "input_hub", fake)
    return fake


def _finished_job(command: str = "echo hello", code: int = 0, sid: str = "sess-1") -> Job:
    job = Job("job-42", command)
    job.ui_call_id = "call-7"
    job.ui_sid = sid
    job.output_log = ["first line", "second line"]
    job.return_code = code
    job.end_time = time.time()
    return job


# ── the notification itself ──────────────────────────────────────────────────


def test_a_finished_job_pushes_its_result_to_the_agent(hub):
    job = _finished_job()
    job._notify_agent()

    assert len(hub.pushed) == 1, hub.pushed
    note = hub.pushed[0]
    assert note["source"] == "system"
    assert note["session_id"] == "sess-1"
    assert "job-42" in note["content"]
    assert "echo hello" in note["content"]
    assert "退出码 0" in note["content"]
    assert "first line" in note["content"]


def test_the_notification_never_interrupts_a_running_turn(hub):
    # The ordinary queue: a turn in flight finishes first and picks the
    # notification up afterwards. An urgent push would cut the turn short.
    _finished_job()._notify_agent()

    assert hub.urgent == [], "the agent was interrupted instead of notified"


def test_a_failed_job_says_so(hub):
    job = _finished_job(command="npm run build", code=1)
    job._notify_agent()

    content = hub.pushed[0]["content"]
    assert "失败" in content
    assert "退出码 1" in content


def test_the_agent_is_told_only_once(hub):
    # Several paths notice a job ending (the reader thread, check_job); the
    # agent must not be handed the same work twice.
    job = _finished_job()
    job._notify_agent()
    job._notify_agent()
    job._notify_agent()

    assert len(hub.pushed) == 1, hub.pushed


def test_a_blocking_job_does_not_notify(hub):
    # The caller waits for the result and gets it as the tool's own result.
    job = _finished_job()
    job.notify_agent = False
    job._notify_agent()

    assert hub.pushed == []


def test_the_output_is_truncated(hub):
    job = _finished_job()
    job.output_log = ["x" * 500 for _ in range(200)]
    job._notify_agent()

    assert len(hub.pushed[0]["content"]) < 6000


# ── end to end, with a real process ──────────────────────────────────────────


def test_a_real_background_job_reaches_the_agent(hub):
    started = time.time()
    result = system_tools.start_job("echo job-output-marker", blocking=False, wait_seconds=0.5)
    assert result.get("status") == "success", result
    assert result["job_id"]

    deadline = time.time() + 20
    while time.time() < deadline and not hub.pushed:
        time.sleep(0.2)

    assert hub.pushed, "the finished job never reached the agent"
    assert "job-output-marker" in hub.pushed[0]["content"]
    assert time.time() - started < 20


def test_a_real_blocking_job_is_not_notified_twice(hub):
    result = system_tools.start_job("echo blocking-marker", blocking=True, max_wait_seconds=15)
    assert result.get("status") == "success", result
    assert result.get("completed") is True, result

    # The result came back through the tool; the agent must not also be told.
    deadline = time.time() + 5
    while time.time() < deadline:
        time.sleep(0.2)
        if hub.pushed:
            break
    assert hub.pushed == [], hub.pushed
