"""The built-in browser: one Playwright session the agent and the user share.

Why it lives here (in the launcher) and not in the panel: a view the agent can operate has to
be driven by something both sides can reach. The Electron `<webview>` is a view inside the
renderer, and an iframe is at the mercy of the site's `X-Frame-Options` — neither can be
clicked by a tool. Playwright can: it renders the page on this machine, and both the agent's
`browser_use` tools and the panel talk to *this* session, so "the browser the agent is using"
and "the browser you are looking at" are the same page. It also means pages that refuse to be
framed (Baidu, GitHub) display fine in the web build, because nothing is framed.

The same page is also handed to the Playwright MCP server: each session launches Chromium with a
CDP port (``cdp_port``) and the MCP is pointed at it with ``--cdp-endpoint``, so a plugin that
believes it drives a browser of its own is in fact driving this one. That is why the url is read
back from the page rather than from Playwright's cache — see ``_sync_state``.

Threading: Playwright's sync objects belong to the thread that created them, so every session
owns one worker thread and all calls are marshalled onto it through a queue. Callers block on a
per-job event; nothing else touches the page.

No SSRF guard on URLs: this is a browser the user/agent drives on their own machine, and the
same agent already has a shell here — refusing `http://localhost:5173` would remove the most
useful target (previewing the app being built) without preventing anything.
"""

from __future__ import annotations

import base64
import logging
import os
import queue
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING, Any, Callable

from opensquad.browser_control import BrowserControl, ControlError
from opensquad.browser_inputs import PanelTargets, position, send_input, wheel
from opensquad.browser_observation import PageObservation

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, ElementHandle, Page, Playwright, ViewportSize

logger = logging.getLogger(__name__)

# The panel's poll shows the last captured frame instead of rendering on every tick — but a cache
# alone is not enough: a CDP client (the Playwright MCP) drives this page without going through any
# method here, so nothing would ever mark it dirty and the panel would freeze on a stale picture.
# A poll whose frame is older than this re-captures. See BrowserSession.frame_now.
FRAME_TTL_S = 0.5
DEFAULT_TIMEOUT_MS = 20_000
# How long a caller waits to learn whether the session got a window (see BrowserSession.ready).
START_TIMEOUT_S = 30.0
VIEWPORT: ViewportSize = {"width": 1280, "height": 800}


def _free_port() -> int:
    """A port Chromium can bind for CDP. Racy in principle; a miss just costs the MCP its
    attachment, never the browser itself."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])
    except Exception:  # noqa: BLE001 - no port simply means "no MCP sharing"
        return 0


class _Job:
    """One call marshalled onto the session's thread."""

    def __init__(self, fn: Callable[[], Any]):
        self.fn = fn
        self.done = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self.cancelled = False


class BrowserSession:
    """A Chromium page plus the thread that owns it."""

    def __init__(self, session_id: str, *, headless: bool | None = None):
        self.id = session_id
        # None means "prefer a real window" — see _launch: a browser you can use beats a picture
        # of one, and a machine with no desktop falls back to headless by itself.
        self.want_headless = headless
        self.headless = bool(headless)
        self.headed = False
        self.window_note = ""
        self.profile_dir = _profile_dir(session_id)
        # Allocated once, not per launch attempt: the MCP is told this port when the session
        # opens, and a headed launch that falls back to headless must not move it.
        self.cdp_port = _free_port()
        self.url = ""
        self.title = ""
        self.error = ""
        self.frame: str = ""  # last screenshot, base64 (what the panel shows)
        self.frame_at: float = 0.0
        self._frame_id = ""
        self._frame_format = "png"
        self._captured_document = ""
        self._document_id = uuid.uuid4().hex
        self._tabs: dict[Any, str] = {}
        self._next_tab = 1
        self._last_action: dict[str, Any] = {}
        self._control = BrowserControl()
        self._targets = PanelTargets()
        self._take_requested = threading.Event()
        self._observation = PageObservation()
        self.closed = False
        # Set once the launch has resolved (a window, or the headless fallback, or an error):
        # a headed launch can take seconds to fail, and until it has, "which shape did we get"
        # is not yet knowable — reporting too early showed "preview only" for sessions that were
        # in fact about to get a real window.
        self.ready = threading.Event()
        self._jobs: queue.Queue[_Job | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lifecycle = threading.Lock()
        self._pw: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    # ── the worker thread ───────────────────────────────────────────────────
    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._launch()
            if self._page is None:
                raise RuntimeError("No page was created")
            self._page.set_default_timeout(DEFAULT_TIMEOUT_MS)
        except Exception as exc:  # noqa: BLE001 - reported through the first call
            self.error = f"could not start a browser: {exc}"
            self._stop()
            logger.warning("[Browser] %s failed to start: %s", self.id, exc)
            self._close_resources()
            return
        finally:
            self.ready.set()
        while True:
            job = self._jobs.get()
            if job is None:  # stop signal
                break
            try:
                if self.closed or job.cancelled:
                    raise RuntimeError("Browser job cancelled")
                job.result = job.fn()
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                job.error = exc
            finally:
                job.done.set()
        self._close_resources()

    def _launch(self) -> None:
        """A real window when one can be shown, headless when it cannot.

        A window is the better half of the deal: the user gets a browser they can actually use —
        hover, caret, selection, right-click — while the agent drives that same window through
        the same Playwright session, so "the browser the agent uses" is still one page. Headless
        remains for machines with no desktop, and for callers that ask for it.
        """
        if not self.want_headless:
            try:
                self._start_context(headless=False)
                self.headed = True
                return
            except Exception as exc:  # noqa: BLE001 - falling back is the point
                self.window_note = f"this machine cannot show a window ({type(exc).__name__}: {exc})"
                logger.info("[Browser] %s: no window (%s); using headless", self.id, exc)
        self._start_context(headless=True)

    def _start_context(self, *, headless: bool) -> None:
        """One persistent profile per session — that is what keeps you logged in across runs."""
        args = ["--no-first-run", "--no-default-browser-check"]
        if self.cdp_port:
            # Playwright drives this browser over its own pipe; the port is a second, additive
            # door so the Playwright MCP can drive the very same page.
            args.append(f"--remote-debugging-port={self.cdp_port}")
        assert self._pw is not None
        self._context = self._pw.chromium.launch_persistent_context(
            user_data_dir=self.profile_dir,
            headless=headless,
            viewport=VIEWPORT,
            args=args,
        )
        self._context.on("page", self._track_page)
        for page in self._context.pages or [self._context.new_page()]:
            self._track_page(page)
        self.headless = headless

    def _close_resources(self) -> None:
        self._observation.clear()
        with suppress(Exception):
            if self._page:
                self._page.close()
        with suppress(Exception):
            if self._context:
                self._context.close()
        with suppress(Exception):
            if self._pw:
                self._pw.stop()
        self._page = self._context = self._pw = None

    def _call(self, fn: Callable[[], Any]) -> Any:
        job = _Job(fn)
        with self._lifecycle:
            if self.error:
                raise RuntimeError(self.error)
            if self.closed:
                raise RuntimeError("browser session is closed")
            self._jobs.put(job)
        if not job.done.wait(timeout=(DEFAULT_TIMEOUT_MS / 1000) + 30):
            job.cancelled = True
            raise TimeoutError("the browser did not answer in time")
        if job.error is not None:
            raise job.error
        return job.result

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name=f"browser-{self.id}", daemon=True)
            self._thread.start()

    def _stop(self) -> None:
        with self._lifecycle:
            if self.closed:
                return
            self.closed = True
            # Do not strand callers behind the stop signal, even on failed launch.
            while True:
                try:
                    pending = self._jobs.get_nowait()
                except queue.Empty:
                    break
                if pending is not None:
                    pending.error = RuntimeError(self.error or "browser session is closed")
                    pending.done.set()
            self._jobs.put(None)

    def close(self, *, force: bool = False) -> dict[str, Any]:
        def guard() -> None:
            self._control.check_agent(reading=True)
            self._stop()

        if force:
            self._stop()
        elif not self.closed:
            self._call(guard)
        if self._thread is not None:
            self._thread.join(timeout=10)
        return {"ok": True, "session_id": self.id}

    # ── tabs and observations (worker thread only) ──────────────────────────
    def _track_page(self, page: Any) -> None:
        if page in self._tabs:
            return
        self._tabs[page] = f"t{self._next_tab}"
        self._next_tab += 1
        page.set_default_timeout(DEFAULT_TIMEOUT_MS)
        page.on("close", lambda: self._forget_page(page))
        page.on("framenavigated", lambda frame: self._navigated(page, frame))
        self._activate(page)

    def _forget_page(self, page: Any) -> None:
        self._tabs.pop(page, None)
        if self._page is page:
            self._activate(next(reversed(self._tabs), None))

    def _navigated(self, page: Page, frame: Any) -> None:
        if self._page is page and frame == page.main_frame:
            self._new_document()

    def _new_document(self) -> None:
        self._targets.clear()
        self._document_id = uuid.uuid4().hex
        self.frame_at = 0
        self.title = self.url = ""
        self._last_action = {}

    def _activate(self, page: Any) -> None:
        if self._page is not page:
            self._page = page
            self._new_document()

    def _current(self) -> Page:
        # Pump Playwright events even when a different CDP client owns the navigation.
        if self._page is not None and not self._page.is_closed():
            try:
                self._page.wait_for_timeout(0)
            except Exception:
                if self._page is not None and not self._page.is_closed():
                    raise
        if self._page is None or self._page.is_closed():
            if self._context is None:
                raise RuntimeError("No active browser context")
            pages = [p for p in self._context.pages if not p.is_closed()]
            self._activate(pages[-1] if pages else self._context.new_page())
        assert self._page is not None
        return self._page

    def _sync_state(self) -> None:
        # Resolving an evaluate call can dispatch a popup or a main-frame navigation.
        # Only publish metadata if it still belongs to the document we just inspected.
        for _ in range(3):
            page = self._current()
            document = self._document_id
            try:
                url, title = page.evaluate("() => [location.href, document.title]")
            except Exception:
                url, title = page.url, ""
            if document == self._document_id and page is self._page:
                self.url, self.title = url, title
                return
        raise ControlError("stale_document", "The page is still navigating")

    def _observe(self, *, brief: bool = False, query: str = "") -> dict[str, Any]:
        for _ in range(2):
            self._sync_state()
            document = self._document_id
            data = self._observation.read(self._page, brief=brief, query=query)
            if self._document_id == document:
                return {**self._state(), **data}
        raise ControlError("stale_document", "The page changed. Read browser_snapshot again.")

    def _state(self) -> dict[str, Any]:
        if self._page is None:
            raise ControlError("stale_document", "Tab closed")
        return {
            "ok": True,
            "session_id": self.id,
            "url": self.url,
            "title": self.title,
            "active_tab": self._tabs.get(self._page),
            "tab_count": len(self._tabs),
            "viewport": self._page.viewport_size or VIEWPORT,
        }

    def _tab_list(self) -> list[dict[str, Any]]:
        return [
            {"id": tab, "url": p.url, "active": p is self._page} for p, tab in self._tabs.items() if not p.is_closed()
        ]

    def _switch_tab(self, tab: str, *, close: bool = False) -> None:
        target = next((p for p, key in self._tabs.items() if key == tab), None)
        if not target or target.is_closed():
            raise ControlError("stale_tab", "Tab closed. Refresh the list of tabs.")
        if close:
            if len(self._tabs) <= 1:
                raise ValueError("Cannot close the last tab")
            target.close()
            self._current().bring_to_front()
        else:
            target.bring_to_front()
            self._activate(target)

    def _after_action(self, kind: str, *, brief: bool = True) -> dict[str, Any]:
        """Do not report a completed click as failed if its page is still changing."""
        self.frame_at = 0
        try:
            page = self._current()
            # Let pending popup, input, animation-frame and focus events arrive.
            page.wait_for_timeout(45)
            if page is not self._page and self._page is not None:
                self._page.wait_for_load_state("domcontentloaded", timeout=1500)
            result = self._observe(brief=brief)
            self._last_action = {"kind": kind, "at": time.time()}
            return result
        except Exception:
            return {
                "ok": True,
                "session_id": self.id,
                "notice": "Action sent. The page changed during observation. Read browser_snapshot before retrying.",
            }

    def _perform(self, kind: str, action: Callable[[Any], Any]) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            self._control.check_agent()
            self.frame_at = 0
            page = self._current()
            document = self._document_id
            point = action(page)
            result = self._after_action(kind)
            if kind == "click" and point and document == self._document_id:
                self._last_action["point"] = point
            return result

        return self._call(run)

    @contextmanager
    def _target(self, page: Page, selector: str, ref: str) -> Iterator[ElementHandle]:
        if selector and ref:
            raise ValueError("Use either ref or selector")
        if ref or selector.startswith("@e"):
            target = self._observation.resolve(page, ref or selector)
        elif selector:
            locator = page.locator(selector)
            if locator.count() > 1:
                raise ValueError("Ambiguous selector. Read browser_snapshot, then choose a single ref.")
            target = locator.element_handle(timeout=5000)
        else:
            raise ValueError("Select a control by its snapshot ref")
        try:
            yield target
        finally:
            with suppress(Exception):
                target.dispose()

    def navigate(self, url: str) -> dict[str, Any]:
        target = str(url or "").strip()
        if not target:
            return {"ok": False, "error": "url is required"}
        if "://" not in target:
            target = ("http://" + target) if target.startswith(("localhost", "127.0.0.1")) else ("https://" + target)
        return self._perform("navigate", lambda p: p.goto(target, wait_until="domcontentloaded"))

    def back(self) -> dict[str, Any]:
        return self._perform("back", lambda p: p.go_back(wait_until="domcontentloaded"))

    def click(
        self, *, selector: str = "", x: float | None = None, y: float | None = None, ref: str = ""
    ) -> dict[str, Any]:
        def run(page: Page) -> dict[str, float] | None:
            if not (selector or ref):
                px, py = position(page, x, y)
                page.mouse.click(px, py)
                return {"x": px, "y": py}

            with self._target(page, selector, ref) as target:
                blank = target.evaluate("el => el.closest('a,form')?.target === '_blank'")
                box = target.bounding_box()
                target.click(timeout=5000)
            if blank:
                # A popup may arrive after click() returns. A blocked popup must never replay it.
                with suppress(Exception):
                    if page is self._page:
                        page.wait_for_event("popup", timeout=800)
                    if page is not self._page and self._page is not None:
                        self._page.wait_for_load_state("domcontentloaded", timeout=1500)
            if box:
                return {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
            return None

        return self._perform("click", run)

    def type_text(self, *, selector: str, text: str, submit: bool = False, ref: str = "") -> dict[str, Any]:
        def run(page: Any) -> None:
            if selector or ref:
                with self._target(page, selector, ref) as target:
                    target.fill(str(text or ""), timeout=5000)
            else:
                page.keyboard.insert_text(str(text or ""))
            if submit:
                page.keyboard.press("Enter")

        return self._perform("type", run)

    def press(self, key: str, ref: str = "") -> dict[str, Any]:
        def run(page: Any) -> None:
            if ref:
                with self._target(page, "", ref) as target:
                    target.press(key, timeout=5000)
            else:
                page.keyboard.press(key or "Enter")

        return self._perform("press", run)

    def scroll(self, dy: float, dx: float = 0, ref: str = "") -> dict[str, Any]:
        def run(page: Any) -> None:
            if ref:
                with self._target(page, "", ref) as target:
                    target.hover(timeout=5000)
            else:
                viewport = page.viewport_size or VIEWPORT
                page.mouse.move(viewport["width"] / 2, viewport["height"] / 2)
            wheel(page, dx, dy)

        return self._perform("scroll", run)

    def select(self, ref: str, label: str) -> dict[str, Any]:
        def run(page: Page) -> None:
            with self._target(page, "", ref) as target:
                target.select_option(label=label, timeout=5000)

        return self._perform("select", run)

    def wait(self, text: str, selector: str, timeout_ms: int) -> dict[str, Any]:
        def run(page: Any) -> None:
            if not (text or selector):
                raise ValueError("Specify text or selector")
            target = page.get_by_text(text) if text else page.locator(selector)
            from playwright.sync_api import TimeoutError as WaitTimeout

            deadline = time.monotonic() + max(100, min(timeout_ms, 15000)) / 1000
            while True:
                if self.closed or self._take_requested.is_set():
                    raise ControlError("user_in_control", "Browser wait interrupted for user control")
                try:
                    target.first.wait_for(
                        state="visible", timeout=max(1, min(120, (deadline - time.monotonic()) * 1000))
                    )
                    return
                except WaitTimeout:
                    if time.monotonic() >= deadline:
                        raise

        return self._perform("wait", run)

    def tabs(self, action: str, tab: str) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            self._control.check_agent()
            self._sync_state()
            if action == "list":
                return {**self._state(), "tabs": self._tab_list()}
            if action not in ("select", "close"):
                raise ValueError("Use list, select or close")
            self._switch_tab(tab, close=action == "close")
            return {**self._after_action("tabs"), "tabs": self._tab_list()}

        return self._call(run)

    def add_cookies(self, cookies: list[Any]) -> dict[str, Any]:
        """Merge imported cookies into this profile and report what took.

        Through the context, never by editing the profile's files: Chromium holds the
        profile open while it runs, and ``add_cookies`` is the supported door. Cookies land
        in the *persistent* profile, so the agent's ``browser_*`` tools, the Playwright MCP
        (same CDP target) and the panel all see one login — across restarts too.

        A cookie Chromium refuses is reported, not raised: one unusable entry must not cost
        the whole export.
        """
        if not cookies:
            return {"ok": False, "error": "no cookies to import"}

        def _add() -> dict[str, Any]:
            self._control.check_agent(reading=True)
            context = self._context
            if context is None:
                raise RuntimeError("the browser is not running")
            added = 0
            failed: list[str] = []
            for cookie in cookies:
                try:
                    context.add_cookies([cookie])
                    added += 1
                except Exception as exc:  # noqa: BLE001 - per-cookie verdict, never fatal
                    label = cookie.get("domain") or cookie.get("url") or "?"
                    failed.append(f"{label} {cookie.get('name') or '?'}: {exc}")
            # Read back so the caller can report what the profile now holds.
            return {"added": added, "failed": failed[:20], "total": len(context.cookies())}

        result = self._call(_add)
        return {"ok": True, "session_id": self.id, "url": self.url, "title": self.title, **result}

    def snapshot(self, query: str = "") -> dict[str, Any]:
        def read() -> dict[str, Any]:
            self._control.check_agent(reading=True)
            result = self._observe(query=query)
            self._control.needs_review = False
            return result

        return self._call(read)

    def _capture(self, full_page: bool = False, *, interactive: bool = False) -> str:
        """Only viewport images can be used for panel input."""
        page = self._page
        if page is None:
            raise ControlError("stale_document", "Tab closed")
        document = self._document_id
        options: dict[str, Any] = {"type": "jpeg", "quality": 85} if interactive else {"type": "png"}
        guard = self._targets.prepare(page) if interactive else None
        captured_id = ""
        try:
            data = page.screenshot(full_page=full_page, timeout=10000 if full_page else 3500, **options)
            if document != self._document_id:
                raise ControlError("stale_document", "The active page changed during capture")
            encoded = base64.b64encode(data).decode("ascii")
            if not full_page:
                if self.frame != encoded or self._captured_document != document:
                    self._frame_id = uuid.uuid4().hex
                    self.frame = encoded
                self._captured_document = document
                self._frame_format = options["type"]
                self.frame_at = time.time()
                captured_id = self._frame_id
            return encoded
        finally:
            if guard is not None:
                self._targets.retain(guard, captured_id)

    def screenshot(self, *, full_page: bool = False) -> dict[str, Any]:
        def capture() -> dict[str, Any]:
            self._control.check_agent(reading=True)
            self._sync_state()
            image = self._capture(full_page)
            self._control.needs_review = False
            return {**self._state(), "png": image, "bytes": len(image)}

        return self._call(capture)

    def _read_frame(self, known: str, owner: str, *, force: bool = False) -> dict[str, Any]:
        control = self._control.status(owner)
        if control["paused"] and not control["mine"]:
            # Do not broadcast a login in progress to other browser panels.
            return {"ok": True, "session_id": self.id, "control": control}
        interactive = control["mine"]
        ttl = 0.15 if interactive else FRAME_TTL_S
        if force or not self.frame or time.time() - self.frame_at > ttl:
            self._sync_state()
            self._capture(interactive=interactive)
        result = {
            **self._state(),
            "frame_id": self._frame_id,
            "document_id": self._captured_document,
            "captured_at": self.frame_at,
            "headed": self.headed,
            "window_note": self.window_note,
            "control": control,
            "tabs": self._tab_list(),
            "last_action": self._last_action,
        }
        if known == self._frame_id:
            result["unchanged"] = True
        else:
            result[self._frame_format] = self.frame
        return result

    def frame_now(self, known: str = "", owner: str = "") -> dict[str, Any]:
        return self._call(lambda: self._read_frame(known, owner))

    def panel_control(self, op: str, owner: str) -> dict[str, Any]:
        def change() -> dict[str, Any]:
            if op == "take":
                if self.headed:
                    raise ControlError("headed", "Use the existing desktop browser window for this session")
                self._control.take(owner)
            elif op in ("release", "detach"):
                self._control.release(owner, detach=op == "detach")
            else:
                raise ValueError("Unknown control request")
            self._observation.clear()
            self._new_document()
            return {"ok": True, "session_id": self.id, "control": self._control.status(owner)}

        if op != "take":
            return self._call(change)
        self._take_requested.set()
        try:
            return self._call(change)
        finally:
            self._take_requested.clear()

    def panel_input(self, body: dict[str, Any]) -> dict[str, Any]:
        """Validate, apply and return the immediate frame in a single worker job."""

        def send() -> dict[str, Any]:
            owner = str(body.get("owner") or "")
            self._control.check_owner(owner, int(body.get("sequence") or 0))
            events = body.get("events")
            if not isinstance(events, list) or not 1 <= len(events) <= 32:
                raise ValueError("Expected 1–32 panel events")
            self.frame_at = 0
            for index, event in enumerate(events):
                page = self._current()
                if self._document_id != body.get("document_id"):
                    raise ControlError(
                        "stale_document", "The displayed document has changed. Refresh before interacting."
                    )
                if not isinstance(event, dict):
                    raise ValueError("Invalid panel event")
                kind = event.get("kind")
                if kind == "resize":
                    width, height = int(event["width"]), int(event["height"])
                    if not (300 <= width <= 1920 and 240 <= height <= 1440):
                        raise ValueError("Invalid viewport size")
                    page.set_viewport_size({"width": width, "height": height})
                    self._new_document()  # points from the previous layout no longer apply
                elif kind in ("tab", "close_tab"):
                    self._switch_tab(str(event.get("tab")), close=kind == "close_tab")
                else:
                    # A click within a single batch may intentionally move keyboard focus.
                    if kind in ("click", "drag") or index == 0:
                        try:
                            self._targets.validate(page, str(body.get("frame_id") or ""), event)
                        except ControlError:
                            self.frame = ""  # an identical-looking replacement needs a fresh guard too
                            raise
                    send_input(page, event)
            try:
                return self._read_frame(str(body.get("frame_id") or ""), owner, force=True)
            except Exception:
                # Never retry a submitted form because a screenshot lost a navigation race.
                return {"ok": True, "refresh": True}

        return self._call(send)

    def plugin(self, body: dict[str, Any]) -> dict[str, Any]:
        """Bracket a shared Playwright MCP call with an exclusive reservation."""

        def run() -> dict[str, Any]:
            if body.get("op") == "begin":
                page = self._current()
                target = ""
                if body.get("target") and self._context is not None:
                    cdp = self._context.new_cdp_session(page)
                    try:
                        target = cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
                    finally:
                        cdp.detach()
                key = self._control.begin_plugin(
                    reading=bool(body.get("reading")), timeout=float(body.get("timeout", 30))
                )
                return {
                    "ok": True,
                    "reservation": key,
                    "index": list(self._tabs).index(page),
                    "tab_count": len(self._tabs),
                    "active_tab": self._tabs.get(page),
                    "target_id": target,
                }
            if body.get("op") != "end":
                raise ValueError("Invalid plugin operation")
            valid = self._control.end_plugin(str(body.get("reservation") or ""), reviewed=bool(body.get("reviewed")))
            if valid:
                self._current()
                index = body.get("index")
                if isinstance(index, int) and 0 <= index < len(self._tabs):
                    self._activate(list(self._tabs)[index])
                self.frame_at = 0
            return {"ok": valid}

        return self._call(run)

    def info(self) -> dict[str, Any]:
        return {
            "session_id": self.id,
            "url": "" if self._control.paused else self.url,
            "title": "" if self._control.paused else self.title,
            "user_in_control": self._control.paused,
            "refresh_required": self._control.needs_review,
            "running": not self.closed and not self.error,
            "error": self.error,
            "has_frame": bool(self.frame),
            # which half of the deal this session got: a real window, or only a preview
            "headed": self.headed,
            "headless": self.headless,
            "profile_dir": self.profile_dir,
            # where the Playwright MCP attaches to drive this same page
            "cdp_port": self.cdp_port,
            "window_note": self.window_note,
        }


# ── registry ────────────────────────────────────────────────────────────────

_SESSIONS: dict[str, BrowserSession] = {}
_LOCK = threading.Lock()


def _profile_dir(session_id: str) -> str:
    """Where this session's cookies live. Persistent, so a login survives a restart."""
    base = (
        os.environ.get("OPENSQUAD_WORKSPACE")
        or os.environ.get("OPENSQUAD_USER_DATA")
        or os.environ.get("OPENSQUAD_APP_DATA")
        or os.path.join(os.path.expanduser("~"), ".opensquad")
    )
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(session_id or "default"))[:64]
    return os.path.join(base, "browser_profiles", safe.strip(".") or "default")


def _env_prefers_headless() -> bool:
    """``OPENSQUAD_BROWSER_HEADLESS=1`` keeps every session headless.

    For test suites and servers: a window per session is fine for a person at a desk and wrong
    for a suite that opens eight of them (and for a machine with nobody watching).
    """
    return str(os.environ.get("OPENSQUAD_BROWSER_HEADLESS") or "").strip().lower() in ("1", "true", "yes", "on")


def open_session(*, session_id: str = "", headless: bool | None = None) -> dict[str, Any]:
    """Start (or reuse) the browser. One session per id, shared by agent and panel.

    ``headless=None`` (the default callers get) prefers a real window and falls back to headless
    if this machine cannot show one; ``headless=True`` is for remote/CI callers that only want
    frames.
    """
    sid = str(session_id or "").strip() or uuid.uuid4().hex[:12]
    if headless is None and _env_prefers_headless():
        headless = True
    with _LOCK:
        existing = _SESSIONS.get(sid)
        reused = existing is not None and not existing.closed
        if existing is not None and reused:
            session = existing
        else:
            session = BrowserSession(sid, headless=headless)
            _SESSIONS[sid] = session
            session.start()
    # Two clients can open simultaneously. Both must wait for the same launch.
    if not session.ready.wait(timeout=START_TIMEOUT_S):
        return {"ok": False, "session_id": sid, "error": "Browser startup timed out"}
    if session.error or session.closed:
        with _LOCK:
            if _SESSIONS.get(sid) is session:
                _SESSIONS.pop(sid, None)
        return {"ok": False, "session_id": sid, "error": session.error or "Session closed"}
    return {"ok": True, "reused": reused, **session.info()}


def _get(session_id: str) -> BrowserSession:
    with _LOCK:
        session = _SESSIONS.get(str(session_id or "").strip())
    if session is None:
        raise KeyError(f"unknown browser session: {session_id}")
    return session


def _action(session_id: str, fn: Callable[[BrowserSession], dict[str, Any]]) -> dict[str, Any]:
    """Run an action, reporting a stale id or a page error instead of raising at the caller."""
    try:
        session = _get(session_id)
    except KeyError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        return fn(session)
    except ControlError as exc:
        return {"ok": False, "session_id": session.id, "code": exc.code, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - the panel/tool gets the reason
        return {"ok": False, "session_id": session.id, "error": f"{type(exc).__name__}: {exc}"}


def navigate(session_id: str, url: str) -> dict[str, Any]:
    return _action(session_id, lambda s: s.navigate(url))


def back(session_id: str) -> dict[str, Any]:
    return _action(session_id, lambda s: s.back())


def click(
    session_id: str, selector: str = "", x: float | None = None, y: float | None = None, ref: str = ""
) -> dict[str, Any]:
    return _action(session_id, lambda s: s.click(selector=selector, x=x, y=y, ref=ref))


def type_text(session_id: str, selector: str, text: str, submit: bool = False, ref: str = "") -> dict[str, Any]:
    return _action(session_id, lambda s: s.type_text(selector=selector, text=text, submit=submit, ref=ref))


def press(session_id: str, key: str, ref: str = "") -> dict[str, Any]:
    return _action(session_id, lambda s: s.press(key, ref))


def scroll(session_id: str, dy: float, dx: float = 0, ref: str = "") -> dict[str, Any]:
    return _action(session_id, lambda s: s.scroll(dy, dx, ref))


def select(session_id: str, ref: str, label: str) -> dict[str, Any]:
    return _action(session_id, lambda s: s.select(ref, label))


def wait(session_id: str, text: str = "", selector: str = "", timeout_ms: int = 5000) -> dict[str, Any]:
    return _action(session_id, lambda s: s.wait(text, selector, timeout_ms))


def tabs(session_id: str, action: str = "list", tab: str = "") -> dict[str, Any]:
    return _action(session_id, lambda s: s.tabs(action, tab))


def snapshot(session_id: str, query: str = "") -> dict[str, Any]:
    return _action(session_id, lambda s: s.snapshot(query))


def screenshot(session_id: str, full_page: bool = False) -> dict[str, Any]:
    return _action(session_id, lambda s: s.screenshot(full_page=full_page))


def frame(session_id: str, known: str = "", owner: str = "") -> dict[str, Any]:
    return _action(session_id, lambda s: s.frame_now(known, owner))


def panel_control(session_id: str, op: str, owner: str) -> dict[str, Any]:
    return _action(session_id, lambda s: s.panel_control(op, owner))


def panel_input(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
    return _action(session_id, lambda s: s.panel_input(body))


def plugin(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
    return _action(session_id, lambda s: s.plugin(body))


def add_cookies(session_id: str, cookies: list[dict[str, Any]]) -> dict[str, Any]:
    """Import cookies for a session, starting the browser when it is not up yet.

    Starting it is the point: the panel can import before anything is open, and the cookies
    have to land in the profile the *agent* will use — not in a second, idle copy of it.
    """
    sid = str(session_id or "").strip()
    with _LOCK:
        live = _SESSIONS.get(sid)
    if live is None or live.closed:
        opened = open_session(session_id=sid, headless=True if sid.startswith("agent-") else None)
        if not opened.get("ok"):
            return {"ok": False, "session_id": sid, "error": opened.get("error")}
        with _LOCK:
            live = _SESSIONS.get(sid)
    result = _action(sid, lambda s: s.add_cookies(cookies))
    if live is not None:
        result.setdefault("profile_dir", live.profile_dir)
    return result


def cdp_endpoint(session_id: str) -> str:
    """Where a CDP client (the Playwright MCP) can reach this session's browser, or ""."""
    try:
        session = _get(session_id)
    except KeyError:
        return ""
    port = int(getattr(session, "cdp_port", 0) or 0)
    return f"http://127.0.0.1:{port}" if port else ""


def close_session(session_id: str) -> dict[str, Any]:
    def stop(session: BrowserSession) -> dict[str, Any]:
        result = session.close()
        with _LOCK:
            if _SESSIONS.get(session.id) is session:
                _SESSIONS.pop(session.id, None)
        return result

    with _LOCK:
        if str(session_id or "").strip() not in _SESSIONS:
            return {"ok": True, "already_closed": True}
    return _action(session_id, stop)


def list_sessions() -> list[dict[str, Any]]:
    with _LOCK:
        return [s.info() for s in _SESSIONS.values()]


def close_all() -> int:
    """Stop every browser (shutdown / tests)."""
    with _LOCK:
        sessions = list(_SESSIONS.values())
        _SESSIONS.clear()
    for session in sessions:
        try:
            session.close(force=True)
        except Exception:
            logger.debug("[Browser] close_all: %s failed", session.id, exc_info=True)
    return len(sessions)
