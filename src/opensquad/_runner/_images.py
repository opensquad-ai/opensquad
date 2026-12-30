"""Which images belong to one input.

A leaf module (no imports from the package) so both ``runner`` and
``_runner._input_handler`` can use it without a cycle.

WHY this exists (measured 2026-10-31): the runner keeps the current turn's
images in a turn-local slot. The group-message paths only updated that slot
when the batch carried images, so a batch WITHOUT images kept the previous
batch's picture — and the next user message was stored with that stale picture
again. One screenshot ended up in the session six times in a row
(``c96961d131`` in the game's design session), which also pushed the request
body past the upstream 8 MB limit and answered every turn with
``413 request_too_large``.

The rule is simple: an input owns exactly the images that came with it — what
the web input brought plus the images of this batch. Never the previous one.
"""

from __future__ import annotations

from typing import Any, Iterable


def merge_batch_images(
    web_images: Iterable[Any] | None,
    batch_images: Iterable[Any] | None,
) -> list[Any]:
    """Images for one input: the web input's own plus this batch's own.

    Never inherits from the previous batch — that is the bug this exists for.
    """
    return list(web_images or []) + list(batch_images or [])
