"""screenshot — the agent's own eyes on this machine's screen.

Different from the built-in browser tool, which sees exactly one page: this
captures the displays themselves, so "what is on my screen right now?" can be
answered about apps the browser tool never renders.

The PNG is written into this plugin's data dir, and its path is then handed to the
same image pipe the vision plugin uses (``vision_tool`` / ``inject_images``, see
``opensquad/vision_inject.py``). That hand-off is the whole point: a tool result is
text, and "captured" without it means the model is told about pixels it never
receives.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any

from opensquad.plugin_api import Context, Plugin, register, tool
from plugins.screenshot.capture import CaptureError, capture_screen

logger = logging.getLogger("plugins.screenshot")

_CAPTURE_HINT = (
    "On macOS the process running the agent needs the Screen Recording permission. "
    "On Windows the capture needs an interactive desktop session (it cannot run inside a "
    "service with no visible desktop)."
)


def _queue_for_model(image_path: str) -> bool:
    """Hand the PNG to the vision pipe so this turn's model call carries it.

    Mirrors the vision plugin: the path goes into ``img_path.txt`` for the serial
    loop's turn-start reader, and is pushed as a ``vision_tool`` / ``inject_images``
    event for the in-turn drains. Returns whether the event (the in-turn path) was
    pushed; a failure is logged and never raised, because the capture itself
    succeeded and the caller can still report the file.
    """
    try:
        from opensquad.input_hub import input_hub

        agent_dir = getattr(input_hub, "agent_dir", "") or ""
        if agent_dir:
            with open(os.path.join(agent_dir, "img_path.txt"), "w", encoding="utf-8") as f:
                f.write(str([image_path]))
    except Exception:
        logger.debug("[screenshot] img_path.txt not written", exc_info=True)

    try:
        from opensquad.event_pipeline import event_pipeline
        from opensquad.vision_inject import VISION_ACTION, VISION_SOURCE

        event_pipeline.push_nowait(
            source=VISION_SOURCE,
            content=f"[Screen capture: {image_path}]",
            metadata={"action": VISION_ACTION, "image_paths": [image_path]},
        )
        return True
    except Exception:
        logger.warning("[screenshot] could not queue the image for the model", exc_info=True)
        return False


@register(
    name="screenshot",
    author="OpenSquad",
    description="Capture the current screen (every display) into an image the agent can look at.",
    version="1.0.0",
    plugin_type="tool",
    display_name="Screen Capture",
    tags=["screen", "screenshot", "vision"],
)
class ScreenshotPlugin(Plugin):
    def __init__(self, context: Context):
        super().__init__(context)

    def on_load(self) -> None:
        logger.info("[screenshot] loaded (data_dir=%s)", self.context.data_dir)

    def _shots_dir(self) -> str:
        base = self.context.data_dir or os.path.join(os.getcwd(), "data", "plugins", "screenshot")
        return os.path.join(base, "shots")

    @tool(
        name="screenshot",
        description="Capture the screen the user is looking at",
        level="extended",
        auto_register=True,
    )
    def capture(self) -> dict[str, Any]:
        """Capture everything currently visible on this machine's displays as one image.

        That is the whole desktop, other applications' windows included. Use it when the
        user asks what is on their screen, when a problem on screen has to be seen rather
        than described, or to check the result of something that changed the desktop. It
        is not a page screenshot: for a web page, prefer the browser tools.

        The image is saved as a PNG and queued for this same turn. Do not sleep or poll for
        it: if your next reply still shows no image, this model has image input disabled
        (model.is_image=false) — say so instead of retrying.
        """
        path = os.path.join(self._shots_dir(), f"screen_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")

        try:
            width, height = capture_screen(path)
        except CaptureError as exc:
            logger.warning("[screenshot] capture failed: %s", exc)
            return {
                "status": "error",
                "message": f"Screen capture failed: {exc}",
                "error": str(exc),
                "hint": _CAPTURE_HINT,
            }

        queued = _queue_for_model(path)
        size_bytes = os.path.getsize(path)
        logger.info("[screenshot] captured %sx%s -> %s (queued=%s)", width, height, path, queued)

        if queued:
            message = (
                f"Captured the screen ({width}x{height}) to {path} and queued it for this turn's "
                "model call. You see it only if this model has image input enabled "
                "(model.is_image=true) — do not sleep or poll waiting for it."
            )
        else:
            message = (
                f"Captured the screen ({width}x{height}) to {path}, but the image could not be "
                "queued for this model call, so you cannot see it. Tell the user the file path."
            )

        return {
            "status": "success",
            "image_path": path,
            "message": message,
            "detail": f"path={path} size={width}x{height} bytes={size_bytes} queued={queued}",
        }
