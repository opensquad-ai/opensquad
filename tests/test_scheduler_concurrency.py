"""Slot ownership and backpressure under independent agent turns."""

import asyncio
from types import SimpleNamespace

import pytest

from opensquad.session_parallel import ParallelTurnScheduler
from opensquad.tasks import hooks


@pytest.mark.asyncio
async def test_queued_turn_wakes_without_poll_or_external_reap():
    scheduler = ParallelTurnScheduler(1)
    gate = asyncio.Event()
    assert await scheduler.acquire_slot("first")
    scheduler.start("first", gate.wait())
    waiter = asyncio.create_task(scheduler.acquire_slot("next", timeout=0.5))
    await asyncio.sleep(0)
    assert not waiter.done()
    gate.set()
    assert await waiter
    scheduler.finish("next")
    assert scheduler.metrics()["completed"] == 1
    assert scheduler.metrics()["timeouts"] == 0


@pytest.mark.asyncio
async def test_early_finish_and_late_cleanup_do_not_release_next_owner():
    scheduler = ParallelTurnScheduler(1)
    gate = asyncio.Event()
    assert await scheduler.acquire_slot("same")
    old = scheduler.start("same", gate.wait())
    scheduler.finish("same", owner=old)
    assert await scheduler.acquire_slot("same")
    other_gate = asyncio.Event()
    task = scheduler.start("same", other_gate.wait())
    gate.set()
    await old
    await asyncio.sleep(0)
    scheduler.finish("same", owner=old)
    assert scheduler.is_session_busy("same") and scheduler.busy_count == 1
    assert not await scheduler.acquire_slot("other", timeout=0.01)
    other_gate.set()
    await task
    assert await scheduler.wait_session_free("same")
    assert not scheduler._idle_events


@pytest.mark.asyncio
async def test_cancel_before_task_starts_and_duplicate_reservation():
    scheduler = ParallelTurnScheduler(2)
    assert await scheduler.acquire_slot("a")
    assert not await scheduler.acquire_slot("a")
    task = scheduler.start("a", asyncio.sleep(60))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert scheduler.metrics()["cancelled"] == 1
    assert scheduler.has_capacity()
    assert scheduler.metrics()["busy"] == scheduler.metrics()["reserved"] == 0


@pytest.mark.asyncio
async def test_task_hook_respects_busy_and_cancels_timed_out_turn(monkeypatch):
    scheduler = ParallelTurnScheduler(1)
    events = []

    async def run(sid, item):
        events.append("started")
        try:
            await asyncio.sleep(60)
        finally:
            events.append("stopped")

    runner = SimpleNamespace(_parallel_scheduler=scheduler, _parallel_session_turn=run)
    monkeypatch.setattr(hooks, "_active_runner", lambda: runner)
    monkeypatch.setattr(hooks, "TURN_MAX_SECONDS", 0.05)
    assert await scheduler.acquire_slot("s")
    result = await hooks.run_session_turn("s", "no overlap")
    assert not result.ok and not events
    scheduler.finish("s")
    result = await hooks.run_session_turn("s", "timeout")
    assert not result.ok and events == ["started", "stopped"]
    assert scheduler.has_capacity()
