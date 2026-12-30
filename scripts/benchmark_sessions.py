"""Offline load test for the real scheduler and session index using generated conversations."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path


def percentile(samples: list[float], fraction: float) -> float:
    return round(sorted(samples)[math.ceil(len(samples) * fraction) - 1], 2)


def seed(root: Path, agent: int, sessions: int) -> None:
    history = root / "history"
    history.mkdir(parents=True)
    for i in range(sessions):
        sid = f"session-{i}"
        messages = []
        for j in range(6):
            messages.extend(
                [
                    {"role": "user", "content": f"Design agent-{agent} item {i}-{j}"},
                    {"role": "assistant", "content": "answer " + "z" * 130},
                ]
            )
        (history / f"{sid}.json").write_text(
            json.dumps(
                {"id": sid, "title": sid, "messages": messages, "events": [], "last_updated": "2026-03-01T12:00:00"}
            ),
            encoding="utf-8",
        )


async def measure(root: Path, args: argparse.Namespace) -> dict:
    from opensquad.context_index import ContextIndex
    from opensquad.session_parallel import (
        ParallelTurnScheduler,
        TurnLocal,
        get_turn_local,
        reset_turn_local,
        set_turn_local,
    )

    logging.getLogger("opensquad.context_index").setLevel(logging.WARNING)
    agents = [ParallelTurnScheduler(args.concurrency) for _ in range(args.agents)]
    samples: dict[str, list[float]] = {"queue_ms": [], "service_ms": [], "end_to_end_ms": []}

    def index(agent: int) -> ContextIndex:
        base = root / str(agent)
        return ContextIndex(str(base / "context.db"), str(base / "sessions"), str(base / "history"))

    for agent in range(args.agents):
        seed(root / str(agent), agent, args.sessions)
        idx = index(agent)
        idx.refresh()
        idx.recall(f"agent-{agent} ", limit=2)

    def query(agent: int, i: int) -> None:
        db = index(agent)
        if i % 2:
            hits = db.recall(f"agent-{agent} ", limit=5)["contexts"]
            if not hits or any(f"agent-{agent} " not in hit["snippet"] for hit in hits):
                raise RuntimeError("cross-agent result or empty recall")
        elif len(db.project_trace(session_limit=10)["sessions"]) != min(10, args.sessions):
            raise RuntimeError("incomplete project trace")

    async def turn(agent: int, i: int, sid: str) -> None:
        token = set_turn_local(TurnLocal(sid=sid))
        try:
            await asyncio.to_thread(query, agent, i)
            local = get_turn_local()
            if local is None or local.sid != sid:
                raise RuntimeError("session context changed during turn")
        finally:
            reset_turn_local(token)

    async def submit(agent: int, i: int) -> None:
        scheduler = agents[agent]
        sid = f"turn-{i}"
        requested = time.perf_counter()
        if not await scheduler.acquire_slot(sid, timeout=60):
            raise TimeoutError("scheduler saturation")
        active = time.perf_counter()
        await scheduler.start(sid, turn(agent, i, sid))
        finished = time.perf_counter()
        samples["queue_ms"].append(1000 * (active - requested))
        samples["service_ms"].append(1000 * (finished - active))
        samples["end_to_end_ms"].append(1000 * (finished - requested))

    if args.memory:
        tracemalloc.start()
    start = time.perf_counter()
    await asyncio.gather(*(submit(a, i) for i in range(args.turns) for a in range(args.agents)))
    elapsed = time.perf_counter() - start
    stats = [s.metrics() for s in agents]
    if any(
        m["busy"] or m["reserved"] or m["completed"] != args.turns or m["peak_busy"] > args.concurrency for m in stats
    ):
        raise RuntimeError("slot accounting mismatch")
    report = {
        "agents": args.agents,
        "sessions_per_agent": args.sessions,
        "turns": args.turns * args.agents,
        "turns_per_second": round(args.agents * args.turns / elapsed, 2),
        "latency": {
            k: {"median": round(statistics.median(v), 2), "p95": percentile(v, 0.95)} for k, v in samples.items()
        },
        "scheduler": stats,
    }
    if args.memory:
        report["peak_python_mib"] = round(tracemalloc.get_traced_memory()[1] / (1024**2), 2)
        tracemalloc.stop()
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default in [("agents", 4), ("sessions", 200), ("turns", 20), ("concurrency", 4)]:
        parser.add_argument("--" + name, type=int, default=default)
    parser.add_argument("--memory", action="store_true", help="Measure Python allocation peak (affects timings)")
    args = parser.parse_args()
    if min(args.agents, args.sessions, args.turns, args.concurrency) < 1:
        parser.error("all counts must be positive")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    with tempfile.TemporaryDirectory(prefix="opensquad-benchmark-") as directory:
        os.environ["OPENSQUAD_WORKSPACE"] = directory
        report = asyncio.run(measure(Path(directory), args))
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
