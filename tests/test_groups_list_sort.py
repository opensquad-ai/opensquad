"""GET /groups 的排序键必须同类型 —— 否则「有消息的群 + 刚建的群」会整表 500。

2026-10-29 现网复现：`/api/groups` 返回 500，前端群列表整块消失（只剩通讯录）。
后端日志里的真因是排序：

    group_list.sort(key=lambda x: x.last_message["timestamp"] if x.last_message
                    else (x.created_at or ""), reverse=True)

`last_message["timestamp"]` 是 `utc_epoch_ms(...)` 的 **int**，而 `created_at` 是
`utc_iso(...)` 的 **字符串**。列表里只要同时存在「有消息的群」和「没有消息的新群」，
Python 3 比较两者就抛 `TypeError: '<' not supported between instances of 'str' and 'int'`，
异常冒到路由 → 500 → 客户端把群列表渲染成空。

修复：两条路径都换算成 epoch ms（int）再排序，并补 id 作为稳定次序。
这里锁住两点：混排不崩、且新群（无消息）按创建时间落到正确位置。
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

_BACKEND_DIR = Path(__file__).resolve().parents[1] / "src" / "opensquad" / "gateway" / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from opensquad.gateway.backend.app import api as gw  # noqa: E402


class _Scalars:
    def __init__(self, values):
        self._values = values

    def all(self):
        return self._values


class _Result:
    def __init__(self, value):
        self._value = value

    def scalars(self):
        return _Scalars(self._value)


class _DB:
    """按顺序吐出预置结果（groups / settings / last messages）。"""

    def __init__(self, results):
        self._results = list(results)

    async def execute(self, *args, **kwargs):
        assert self._results, "more queries than the test prepared"
        return _Result(self._results.pop(0))


def _handler(path: str, method: str):
    for route in gw.router.routes:
        if getattr(route, "path", "") == path and method in (getattr(route, "methods", set()) or set()):
            return route.endpoint
    raise AssertionError(f"{method} {path} not found")


def _group(**over):
    base = dict(
        id="g1",
        name="群",
        avatar=None,
        description=None,
        is_private=False,
        notification_sound_enabled=True,
        created_by="7",
        created_at=datetime(2026, 10, 20, 12, 0, 0),
    )
    base.update(over)
    return SimpleNamespace(**base)


def _message(**over):
    base = dict(
        id="m1",
        group_id="g1",
        sender_id="7",
        content="hi",
        type=gw.MessageType.TEXT,
        timestamp=datetime(2026, 10, 25, 12, 0, 0),
    )
    base.update(over)
    return SimpleNamespace(**base)


def _list_groups(db):
    return asyncio.run(_handler("/groups", "GET")(current_user=SimpleNamespace(id="7"), db=db))


def test_a_fresh_group_next_to_a_talkative_one_no_longer_crashes():
    # 群 1 有消息（epoch ms），群 2 没有任何消息（排序回退到 ISO created_at）。
    # 修复前这里直接 TypeError；修复后必须两个都返回。
    old_group = _group(id="g-old", name="老群", created_at=datetime(2026, 10, 1, 0, 0, 0))
    new_group = _group(id="g-new", name="刚建的群", created_at=datetime(2026, 10, 28, 9, 0, 0))
    db = _DB(
        [
            [old_group, new_group],
            [],
            [_message(group_id="g-old", timestamp=datetime(2026, 10, 20, 12, 0, 0))],
        ]
    )

    items = _list_groups(db)

    assert [i.id for i in items] == ["g-new", "g-old"]
    # 列表字段本身不受影响：有消息的群带 last_message，新群没有。
    assert items[1].last_message is not None
    assert items[0].last_message is None


def test_messages_still_sort_newest_first():
    a = _group(id="ga", created_at=datetime(2026, 10, 1, 0, 0, 0))
    b = _group(id="gb", created_at=datetime(2026, 10, 1, 0, 0, 0))
    db = _DB(
        [
            [a, b],
            [],
            [
                _message(id="m-a", group_id="ga", timestamp=datetime(2026, 10, 20, 12, 0, 0)),
                _message(id="m-b", group_id="gb", timestamp=datetime(2026, 10, 27, 12, 0, 0)),
            ],
        ]
    )

    items = _list_groups(db)

    assert [i.id for i in items] == ["gb", "ga"]
