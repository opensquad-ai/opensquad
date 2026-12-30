"""A batch of group messages owns its images — it never inherits them.

Measured 2026-10-31 in the game-design agent's session: one screenshot
(``c96961d131``) appeared in SIX consecutive user messages, and the session file
grew to 8.28 MB — past the upstream 8 MB request-body limit, so every turn
answered ``413 request_too_large``.

The cause: the runner keeps the current turn's images in a turn-local slot, and
the group-message paths only updated that slot when the batch carried images.
A batch WITHOUT images therefore kept the previous picture, and the next user
message was stored with it again.

These lock both halves: the merge helper's semantics, and the call sites being
unconditional (the ``if all_images:`` guard is what let the stale image
through).
"""

from __future__ import annotations

import pathlib
import re

from opensquad._runner._images import merge_batch_images

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNNER = (ROOT / "src" / "opensquad" / "runner.py").read_text(encoding="utf-8")
HANDLER = (ROOT / "src" / "opensquad" / "_runner" / "_input_handler.py").read_text(encoding="utf-8")

#: The assignment must be a plain call — no conditional expression hiding on the
#: same line, and no guard line above it.
PURE_ASSIGNMENT = re.compile(r"^\s*\w+\._current_images = merge_batch_images\(.*?\)\s*$")
ASSIGNMENT = "._current_images = merge_batch_images("
GUARD = "if all_images:"


def test_the_merge_keeps_the_web_input_and_this_batch_only():
    assert merge_batch_images(["web.png"], ["group.png"]) == ["web.png", "group.png"]
    assert merge_batch_images(None, ["group.png"]) == ["group.png"]
    assert merge_batch_images(["web.png"], None) == ["web.png"]


def test_a_batch_without_images_owns_nothing():
    # The point of the whole fix: no image means the slot must end up empty,
    # not "whatever was there before".
    assert merge_batch_images(None, None) == []
    assert merge_batch_images([], []) == []


def test_the_result_is_a_fresh_list():
    web = ["a.png"]
    out = merge_batch_images(web, None)
    out.append("b.png")
    assert web == ["a.png"], "the caller's list was mutated"


def test_every_group_message_path_assigns_unconditionally():
    # Two paths in runner.py, one in _input_handler.py.
    sites = [i for i, line in enumerate(RUNNER.split("\n")) if ASSIGNMENT in line]
    sites += [i for i, line in enumerate(HANDLER.split("\n")) if ASSIGNMENT in line]
    assert len(sites) == 3, sites

    for text, name in ((RUNNER, "runner.py"), (HANDLER, "_input_handler.py")):
        lines = text.split("\n")
        for i, line in enumerate(lines):
            if ASSIGNMENT not in line:
                continue
            above = lines[i - 1].strip() if i else ""
            assert above != GUARD, (
                f"{name}:{i + 1} — the assignment is still behind an `if all_images:` "
                "guard, so a batch without images inherits the previous one"
            )
            assert PURE_ASSIGNMENT.match(line), f"{name}:{i + 1} — the assignment is conditional: {line.strip()!r}"
            assert " if " not in line, f"{name}:{i + 1} — the assignment hides a condition: {line.strip()!r}"


def test_the_old_accumulating_expression_is_gone():
    assert "(self._current_images or []) + all_images" not in RUNNER
