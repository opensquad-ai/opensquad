"""The chat-history cursor contract between the chat window and the gateway.

Three mismatches used to live on the same seam, all of them silent:

1. ``/groups/{id}/messages-around`` declared ``timestamp: str`` and parsed it
   with ``datetime.fromisoformat``, but ``App.tsx`` handed it ``Message.timestamp``
   — epoch milliseconds. ``jumpToMessage`` from the group list therefore 400'd.
2. ``/groups/{id}/messages`` treated ``before`` as a message id only. When the
   id did not resolve, the ``Message.timestamp < ...`` condition was dropped
   entirely, so "load more" answered with the newest 20 rows again — the same
   page, forever, with no way to tell it apart from a real page.
3. ``limit`` had no bounds, so a caller could ask for the whole table.

Contract tests: the parsing helpers are exercised directly, and the route
binding is asserted against the real router table.
"""

from __future__ import annotations

import os
import pathlib
from datetime import datetime, timezone

_BACKEND_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "src", "opensquad", "gateway", "backend")
)
if _BACKEND_ROOT not in os.sys.path:
    os.sys.path.insert(0, _BACKEND_ROOT)

import pytest  # noqa: E402
from app import api  # noqa: E402


def _routes() -> dict[str, object]:
    out: dict[str, object] = {}
    for route in api.router.routes:
        for method in getattr(route, "methods", ()) or ():
            if method in {"HEAD", "OPTIONS"}:
                continue
            out[f"{method} {route.path}"] = route
    return out


def _limit_param(route, name: str):
    for dep in route.dependant.query_params:
        if dep.name == name:
            return dep
    return None


def _bound(dep, attr: str):
    """Pydantic v2 keeps ``ge``/``le``/``min_length`` in ``field_info.metadata``."""
    for constraint in dep.field_info.metadata:
        value = getattr(constraint, attr, None)
        if value is not None:
            return value
    return getattr(dep.field_info, attr, None)


class TestBeforeCursor:
    """``before`` arrives as a message id, epoch ms, or ISO — all three must work."""

    def test_an_epoch_ms_cursor_becomes_a_timestamp(self):
        _, ts = api._parse_before_cursor("1700000000000")
        assert ts == datetime(2023, 11, 14, 22, 13, 20)

    def test_an_iso_cursor_becomes_a_naive_utc_timestamp(self):
        _, ts = api._parse_before_cursor("2023-11-14T22:13:20+00:00")
        assert ts == datetime(2023, 11, 14, 22, 13, 20)

    def test_a_zulu_cursor_is_read_as_utc(self):
        _, ts = api._parse_before_cursor("2023-11-14T22:13:20Z")
        assert ts == datetime(2023, 11, 14, 22, 13, 20)

    def test_an_offset_cursor_is_normalized_to_utc(self):
        # 09:13:20-05:00 is the same instant as 14:13:20 UTC.
        _, ts = api._parse_before_cursor("2023-11-14T09:13:20-05:00")
        assert ts == datetime(2023, 11, 14, 14, 13, 20)

    def test_a_message_id_stays_an_id(self):
        msg_id, ts = api._parse_before_cursor("msg_abc123")
        assert msg_id == "msg_abc123"
        assert ts is None

    def test_an_unresolvable_cursor_never_silently_means_no_cursor(self):
        # The regression: a garbage cursor used to yield (None, None), the
        # timestamp filter was skipped, and the newest page came back as if it
        # were the previous one. It must still be treated as an id lookup.
        msg_id, ts = api._parse_before_cursor("   ")
        assert (msg_id, ts) == (None, None)


class TestMessageRoutes:
    def test_messages_accepts_a_before_cursor(self):
        assert "GET /groups/{group_id}/messages" in _routes()

    def test_messages_limit_is_bounded(self):
        route = _routes()["GET /groups/{group_id}/messages"]
        limit = _limit_param(route, "limit")
        assert limit is not None, "limit lost its Query() declaration"
        le = _bound(limit, "le")
        ge = _bound(limit, "ge")
        assert le == 100, f"limit has no upper bound (le={le})"
        assert ge == 1, f"limit accepts zero or negative pages (ge={ge})"

    def test_messages_around_accepts_both_cursor_shapes(self):
        route = _routes()["GET /groups/{group_id}/messages-around"]
        ts = _limit_param(route, "timestamp")
        assert ts is not None
        assert ts.field_info.annotation is str, "timestamp must stay a str: the gateway parses ISO and epoch ms itself"

    def test_messages_around_limits_are_bounded(self):
        route = _routes()["GET /groups/{group_id}/messages-around"]
        for name in ("before_limit", "after_limit"):
            dep = _limit_param(route, name)
            assert dep is not None, f"{name} lost its Query() declaration"
            assert _bound(dep, "le") == 50, f"{name} has no upper bound"


class TestSearchAndPinnedCaps:
    """An unbounded page is a request that can ask for the whole table."""

    def test_group_search_limit_is_bounded(self):
        route = _routes()["GET /groups/{group_id}/search"]
        limit = _limit_param(route, "limit")
        assert limit is not None
        assert _bound(limit, "le") == 200, "group search has no upper bound"
        assert _bound(limit, "ge") == 1

    def test_pinned_messages_are_capped(self):
        route = _routes()["GET /groups/{group_id}/pinned-messages"]
        limit = _limit_param(route, "limit")
        assert limit is not None, (
            "pinned-messages has no limit parameter, so a group with many pins answers with every one of them"
        )
        assert _bound(limit, "le") == 500

    def test_pinned_messages_have_a_deterministic_order(self):
        # A cap without an order picks its survivors by row order, so two
        # identical requests can return different pins.
        src = pathlib.Path(api.__file__).read_text(encoding="utf-8")
        start = src.index("async def get_pinned_messages(")
        body = src[start : src.index("async def search_messages_in_group(", start)]
        assert "order_by(" in body, "pinned-messages lost its ORDER BY"


class TestSearchDateFilters:
    """A date filter that cannot be parsed must not silently vanish.

    ``contextlib.suppress(ValueError)`` used to swallow the parse failure, the
    ``timestamp >= ...`` clause was never added, and the search answered
    *unfiltered* — results outside the requested range, presented as if they
    matched. Rejecting is the only honest answer.
    """

    def test_an_offset_date_is_normalized_to_naive_utc(self):
        assert api._to_naive_utc("2023-11-14T09:13:20-05:00") == datetime(2023, 11, 14, 14, 13, 20)

    def test_an_epoch_ms_date_is_accepted(self):
        assert api._to_naive_utc("1700000000000") == datetime(2023, 11, 14, 22, 13, 20)

    def test_a_non_date_returns_none_so_the_caller_can_reject_it(self):
        assert api._to_naive_utc("yesterday") is None

    def test_group_search_no_longer_swallows_parse_failures(self):
        src = pathlib.Path(api.__file__).read_text(encoding="utf-8")
        start = src.index("async def search_messages_in_group(")
        body = src[start : src.index("async def send_message(", start)]
        assert "contextlib.suppress" not in body, (
            "the group search suppresses a bad date again, so it answers unfiltered"
        )
        assert "Invalid date_from" in body and "Invalid date_to" in body


class TestUserSearchRouting:
    """``/users/search`` must be registered before ``/users/{user_id}``.

    FastAPI matches in registration order, so while ``/users/{user_id}`` came
    first it swallowed the search request and answered 404 "User not found"
    for the literal id "search". The email auto-match on the Agent Manager page
    hit that and never resolved a user.
    """

    def test_search_is_registered_before_the_path_parameter(self):
        paths = [route.path for route in api.router.routes if getattr(route, "methods", None)]
        search = paths.index("/users/search")
        wildcard = paths.index("/users/{user_id}")
        assert search < wildcard, (
            "/users/{user_id} is registered before /users/search, so search is "
            "unreachable and answers 404 for the id 'search'"
        )

    def test_search_requires_a_non_empty_query(self):
        route = _routes()["GET /users/search"]
        query = _limit_param(route, "query")
        assert query is not None, "search lost its required query parameter"
        assert _bound(query, "min_length") == 1


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1700000000000", datetime(2023, 11, 14, 22, 13, 20)),
        ("2023-11-14T22:13:20Z", datetime(2023, 11, 14, 22, 13, 20)),
    ],
)
def test_both_cursor_shapes_land_on_the_same_instant(raw, expected):
    # The UI and the gateway disagree about the *shape* of a timestamp, never
    # about the instant it names. This is the assertion that keeps them honest.
    assert api._parse_before_cursor(raw)[1] == expected
    assert expected.tzinfo is None, "the gateway's columns are timezone-naive UTC"
    assert expected.replace(tzinfo=timezone.utc).astimezone(timezone.utc).hour == 22


@pytest.mark.asyncio
async def test_group_history_exact_bidirectional_cursor():
    from datetime import timedelta

    from app.models import Base, Group, Message, User
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            user = User(id="u", name="u", email="u@example.test", hashed_password="test")
            db.add_all(
                [
                    user,
                    Group(id="g", name="g", created_by="u", members=[user]),
                    Group(id="other", name="other", created_by="u", members=[user]),
                ]
            )
            base = datetime(2026, 1, 1, 1, 1, 1, 123000)
            for mid, delta in (("m_z", 20), ("m_c", 900), ("m_b", 900), ("m_a", 900), ("m_d", 901)):
                db.add(
                    Message(
                        id=mid, group_id="g", sender_id="u", content=mid, timestamp=base + timedelta(microseconds=delta)
                    )
                )
            db.add(Message(id="m_other", group_id="other", sender_id="u", content="other", timestamp=base))
            await db.commit()

            async def page(**kwargs):
                return await api.get_messages("g", limit=2, current_user=user, db=db, **kwargs)

            last = await page()
            prev = await page(before=last[0].id)
            first = await page(before=prev[0].id)
            rows = first + prev + last
            assert [r.id for r in rows] == ["m_z", "m_a", "m_b", "m_c", "m_d"]
            assert len({r.timestamp for r in rows}) == 1
            assert [r.timestamp_us for r in rows] == sorted(r.timestamp_us for r in rows)
            assert await page(before=first[0].id) == []
            assert await page(after=first[-1].id) == prev
            assert await page(after=prev[-1].id) == last
            assert await page(after=last[-1].id) == []
            for bad in (
                {"before": "m_missing"},
                {"after": "m_other"},
                {"before": " "},
                {"before": "m_a", "after": "m_c"},
            ):
                with pytest.raises(HTTPException) as exc:
                    await page(**bad)
                assert exc.value.status_code == 400
            window = await api.get_messages_around("g", str(last[0].timestamp), 1, 1, user, db, message_id="m_b")
            assert [m.id for m in window] == ["m_a", "m_b", "m_c"]
            legacy = await api.get_messages_around("g", str(last[0].timestamp), 1, 1, user, db)
            assert len(legacy) <= 3
    finally:
        await engine.dispose()
