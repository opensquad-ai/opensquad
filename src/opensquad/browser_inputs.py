"""Input for the web panel. Coordinates are CSS pixels in the displayed viewport."""

from __future__ import annotations

import math
from typing import Any
from urllib.parse import urlsplit

from opensquad.browser_control import ControlError


def position(page: Any, x: Any, y: Any) -> tuple[float, float]:
    viewport = page.viewport_size
    if x is None or y is None or not viewport:
        raise ValueError("Provide a selector, a ref, or viewport x and y")
    px, py = float(x), float(y)
    if not (0 <= px < viewport["width"] and 0 <= py < viewport["height"]):
        raise ValueError("Point is outside the current viewport. Refresh the screenshot.")
    return px, py


def wheel(page: Any, dx: Any, dy: Any) -> None:
    x, y = float(dx), float(dy)
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError("Invalid wheel distance")
    page.mouse.wheel(max(-5000, min(x, 5000)), max(-5000, min(y, 5000)))


def send_input(page: Any, event: dict[str, Any]) -> None:
    """Handle a single panel action. Never execute script or use the host clipboard."""
    kind = event.get("kind")
    if kind in ("click", "move", "drag", "wheel"):
        x, y = position(page, event.get("x"), event.get("y"))
        if kind == "click":
            if event.get("double"):
                # The first click was already sent without waiting for a second one.
                page.mouse.move(x, y)
                page.mouse.down(click_count=2)
                page.mouse.up(click_count=2)
            else:
                page.mouse.click(x, y)
        else:
            page.mouse.move(x, y)
            if kind == "wheel":
                wheel(page, event.get("dx", 0), event.get("dy", 0))
            elif kind == "drag":
                end = position(page, event.get("endX"), event.get("endY"))
                page.mouse.down()
                try:
                    page.mouse.move(*end, steps=12)
                finally:
                    page.mouse.up()
    elif kind == "text":
        text = str(event.get("text") or "")
        if len(text) > 65536:
            raise ValueError("Paste at most 65536 characters at a time")
        # Committed IME text and paste, including non-Latin input.
        if len(text) == 1 and text.isascii() and text.isprintable():
            page.keyboard.type(text)
        else:
            page.keyboard.insert_text(text)
    elif kind == "key":
        key = str(event.get("key") or "")
        if not key or len(key) > 64:
            raise ValueError("Invalid key")
        page.keyboard.press(key)
    elif kind == "navigate":
        target = str(event.get("url") or "").strip()
        if urlsplit(target).scheme not in ("http", "https") or not urlsplit(target).hostname:
            raise ControlError("invalid_url", "Enter an HTTP or HTTPS address")
        page.goto(target, wait_until="domcontentloaded")
    elif kind in ("back", "forward", "reload"):
        {"back": page.go_back, "forward": page.go_forward, "reload": page.reload}[kind](wait_until="domcontentloaded")
    else:
        raise ValueError("Unsupported panel action")


# A frame id alone changes on caret blinks, videos, and animation. Keep a small
# number of page-local, weak references instead of sending DOM contents to Web.
_CAPTURE_TARGETS = """() => {
    const state = new WeakMap();
    const control = 'a,button,input,select,textarea,label,summary,[role],[contenteditable],[onclick]';
    const describe = el => {
        const r = el.getBoundingClientRect();
        const label = (el.matches(control) || !el.childElementCount)
            ? (el.textContent || '').slice(0, 256) : '';
        return [r.x,r.y,r.width,r.height,el.getAttribute('href'),el.getAttribute('aria-label'),
                el.getAttribute('name'),el.getAttribute('type'),el.disabled,label];
    };
    const remember = root => {
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot) remember(el.shadowRoot);
            const r = el.getBoundingClientRect();
            if (r.width && r.height && r.right > 0 && r.bottom > 0 && r.left < innerWidth && r.top < innerHeight)
                state.set(el, describe(el));
        }
    };
    remember(document);
    const focus = document.activeElement;
    return ({kind, x, y}) => {
        if (kind === 'focus') return document.activeElement === focus;
        let el = document.elementFromPoint(x, y);
        while (el?.shadowRoot) {
            const inner = el.shadowRoot.elementFromPoint(x, y);
            if (!inner || inner === el) break;
            el = inner;
        }
        if (!el) return false;
        const hit = el.closest(control) || el;
        const before = state.get(hit);
        if (!before) return false;
        const after = describe(hit);
        return before.every((v, i) => i < 4 ? Math.abs(v - after[i]) < 1 : v === after[i]);
    };
}"""


class PanelTargets:
    """Frame-bound interaction guards. Access only from the browser worker."""

    def __init__(self) -> None:
        self._frames: dict[str, Any] = {}

    def clear(self) -> None:
        for handle in self._frames.values():
            self._dispose(handle)
        self._frames.clear()

    @staticmethod
    def _dispose(handle: Any) -> None:
        from contextlib import suppress

        with suppress(Exception):
            handle.dispose()

    def prepare(self, page: Any) -> Any:
        # Capture identity before the pixels. A button replaced during screenshot
        # must not become the accepted target for an image of the previous one.
        return page.evaluate_handle(_CAPTURE_TARGETS)

    def retain(self, handle: Any, frame_id: str) -> None:
        if not frame_id or frame_id in self._frames:
            self._dispose(handle)
            return
        self._frames[frame_id] = handle
        if len(self._frames) > 4:
            self._dispose(self._frames.pop(next(iter(self._frames))))

    def validate(self, page: Any, frame_id: str, event: dict[str, Any]) -> None:
        kind = event.get("kind")
        if kind not in ("click", "drag", "text", "key"):
            return
        handle = self._frames.get(frame_id)
        points: list[dict[str, Any]] = [{"kind": "focus"}]
        if kind in ("click", "drag"):
            x, y = position(page, event.get("x"), event.get("y"))
            points = [{"x": x, "y": y}]
            if kind == "drag":
                x, y = position(page, event.get("endX"), event.get("endY"))
                points.append({"x": x, "y": y})
        try:
            if handle and all(handle.evaluate("(check, p) => check(p)", point) for point in points):
                return
        except Exception:
            pass  # navigation or a destroyed execution context
        raise ControlError("stale_target", "The target changed. Refresh and confirm before interacting.")
