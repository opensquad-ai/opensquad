"""Exclusive control of a shared browser. All transitions run on its Playwright worker.

Closing a panel or losing the network must not silently give a half-finished login to
automation. After a missed heartbeat another panel may reclaim the controls, but only
an explicit handback re-enables automation.
"""

from __future__ import annotations

import time
import uuid
from typing import Any


class ControlError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class BrowserControl:
    OWNER_TTL = 30

    def __init__(self) -> None:
        self.paused = False
        self.needs_review = False
        self._owner = ""
        self._last_seen = 0.0
        self._sequence = 0
        self._plugin_id = ""
        self._plugin_until = 0.0

    def _plugin_busy(self) -> bool:
        return bool(self._plugin_id) and time.monotonic() < self._plugin_until

    def status(self, owner: str = "") -> dict[str, Any]:
        mine = bool(owner and owner == self._owner)
        if mine:
            self._last_seen = time.monotonic()
        return {
            "paused": self.paused,
            "mine": mine,
            "available": not self._owner or mine or time.monotonic() - self._last_seen > self.OWNER_TTL,
        }

    def take(self, owner: str) -> None:
        if len(owner) < 24 or len(owner) > 128:
            raise ControlError("invalid_owner", "Missing panel identifier")
        if self._plugin_busy():
            raise ControlError("busy", "The current Playwright operation is still running")
        if not self.status(owner)["available"]:
            raise ControlError("occupied", "Another panel controls this page")
        if self._owner != owner:
            self._sequence = 0
        self.paused = True
        self._owner = owner
        self._last_seen = time.monotonic()

    def check_owner(self, owner: str, sequence: int) -> None:
        if not self.status(owner)["mine"]:
            raise ControlError("lost_control", "Take control before sending input")
        # A timed-out WS request can also reach the launcher via its HTTP fallback.
        if sequence <= self._sequence:
            raise ControlError("duplicate", "Input already processed")
        self._sequence = sequence

    def release(self, owner: str, *, detach: bool = False) -> None:
        if not self.status(owner)["mine"]:
            raise ControlError("lost_control", "This panel no longer controls the browser")
        self._owner = ""
        self.paused = detach
        self.needs_review = True

    def check_agent(self, *, reading: bool = False) -> None:
        if self.paused:
            raise ControlError(
                "user_in_control",
                "The user has taken control of the shared browser. Stop browser calls and wait for handback. "
                "Do not switch sessions or use another browser. Then read browser_snapshot before continuing.",
            )
        if self._plugin_busy():
            raise ControlError("busy", "A Playwright operation is in progress")
        if self.needs_review and not reading:
            raise ControlError(
                "refresh_required",
                "The user handed back a changed page. Read browser_snapshot or browser_screenshot first. "
                "Discard old references and check what has already been completed.",
            )

    def begin_plugin(self, *, reading: bool, timeout: float) -> str:
        """Reserve the page while the shared Playwright MCP runs outside the worker."""
        self.check_agent(reading=reading)
        self._plugin_id = uuid.uuid4().hex
        self._plugin_until = time.monotonic() + min(600, max(10, timeout + 5))
        return self._plugin_id

    def end_plugin(self, reservation: str, *, reviewed: bool) -> bool:
        if reservation and reservation == self._plugin_id:
            self._plugin_id = ""
            if reviewed and not self.paused:
                self.needs_review = False
            return not self.paused
        return False
