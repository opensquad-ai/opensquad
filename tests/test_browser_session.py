"""The built-in browser session: a real Chromium that the agent's tools and the panel share.

The point of this module is that there is exactly ONE page — the one the agent clicks and the
one the user sees — so the test drives a real browser: navigate, click, type, screenshot, and a
local file so nothing here needs the network.
"""

from __future__ import annotations

import base64
import os
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import opensquad.browser_session as bs  # noqa: E402

# Every session in this suite is headless: a window per test would put eight browser windows on
# screen mid-run. The window path has a test of its own (test_a_window_is_opened_when_asked).
os.environ.setdefault("OPENSQUAD_BROWSER_HEADLESS", "1")


def _browser_available() -> bool:
    """True when Playwright can actually start a Chromium here.

    Installing the *package* is not the same as having the *browser*: CI jobs that only run
    `uv sync` fail every test in this file with "Executable doesn't exist at ...". The tests are
    worth keeping (they are the only real coverage of the session), so probe once and skip the
    module with a reason instead of reporting eight failures.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            browser.close()
        return True
    except Exception:
        return False


if not _browser_available():
    pytest.skip("Playwright is installed but no Chromium binary is available here", allow_module_level=True)


@pytest.fixture(autouse=True)
def clean_sessions():
    """Every browser is closed, whatever the test did."""
    yield
    bs.close_all()


def _page(tmp_path: Path, marker: str = "opensquad-browser-ok") -> Path:
    # One file per marker: two "pages" that share a filename are the same page.
    path = tmp_path / f"{marker}.html"
    path.write_text(
        "<html><head><title>" + marker + "</title></head><body>"
        f"<h1>{marker}</h1>"
        "<a href='https://example.com/x'>link</a>"
        "<input id='box'>"
        "<button id='go' onclick=\"document.getElementById('out').textContent="
        "document.getElementById('box').value\">go</button>"
        "<div id='out'></div>"
        "</body></html>",
        encoding="utf-8",
    )
    return path


def test_a_session_renders_navigates_and_captures(tmp_path):
    opened = bs.open_session(session_id="b1")

    assert opened["ok"] is True, opened
    assert opened["running"] is True

    nav = bs.navigate("b1", _page(tmp_path).as_uri())

    assert nav["ok"] is True, nav
    assert nav["title"] == "opensquad-browser-ok"
    assert nav["url"].startswith("file:")

    shot = bs.screenshot("b1")
    assert shot["ok"] is True, shot
    # a real PNG, not an empty placeholder
    assert base64.b64decode(shot["png"])[:8] == b"\x89PNG\r\n\x1a\n"
    assert shot["bytes"] > 1000

    snap = bs.snapshot("b1")
    assert "opensquad-browser-ok" in snap["text"]
    assert any("example.com" in link for link in snap["links"])

    # the panel's poll hands back the frame already captured — no new render per tick
    frame = bs.frame("b1")
    assert frame["ok"] is True and frame["png"] == shot["png"]


def test_typing_and_clicking_change_the_shared_page(tmp_path):
    bs.open_session(session_id="b2")
    bs.navigate("b2", _page(tmp_path).as_uri())

    typed = bs.type_text("b2", "#box", "hello-from-the-agent")
    assert typed["ok"] is True, typed
    clicked = bs.click("b2", "#go")
    assert clicked["ok"] is True, clicked

    after = bs.snapshot("b2")

    assert "hello-from-the-agent" in after["text"], after["text"][:400]
    # …and the frame the user would see was refreshed by the action
    assert bs.frame("b2")["ok"] is True


def test_an_external_cdp_client_drives_the_same_page(tmp_path):
    """The Playwright MCP is pointed at this session's CDP port — so a second client, which
    believes it owns a browser, must land on the page the session already has, and the session
    must see what that client did."""
    from playwright.sync_api import sync_playwright

    opened = bs.open_session(session_id="cdp1")
    assert opened["ok"] is True, opened

    endpoint = bs.cdp_endpoint("cdp1")
    assert endpoint.startswith("http://127.0.0.1:"), endpoint

    bs.navigate("cdp1", _page(tmp_path).as_uri())

    with sync_playwright() as pw:
        other = pw.chromium.connect_over_cdp(endpoint)
        try:
            context = other.contexts[0]
            page = context.pages[0]
            assert page.title() == "opensquad-browser-ok"

            page.fill("#box", "from-the-other-client")
            page.click("#go")

            # the session sees the other client's work
            assert "from-the-other-client" in bs.snapshot("cdp1")["text"]
            assert bs.frame("cdp1")["ok"] is True
        finally:
            other.close()


def test_the_panel_frame_follows_a_change_made_by_an_external_cdp_client(tmp_path, monkeypatch):
    """The plugin drives the page over CDP and calls none of this module's methods, so nothing
    marks the cached frame dirty. The poll's TTL is the only thing keeping the preview live —
    without it the panel froze on whatever was captured last, which is the whole point of the
    request this covers."""
    from playwright.sync_api import sync_playwright

    # What is under test is "the cache expired", not "0.5 s went by"; a negative TTL says that
    # without a sleep.
    monkeypatch.setattr(bs, "FRAME_TTL_S", -1.0)

    opened = bs.open_session(session_id="cdp2")
    assert opened["ok"] is True, opened
    endpoint = bs.cdp_endpoint("cdp2")
    bs.navigate("cdp2", _page(tmp_path, "before-the-plugin").as_uri())

    before = bs.frame("cdp2")
    assert before["ok"] is True and before["title"] == "before-the-plugin"

    with sync_playwright() as pw:
        other = pw.chromium.connect_over_cdp(endpoint)
        try:
            page = other.contexts[0].pages[0]
            page.goto(_page(tmp_path, "after-the-plugin").as_uri(), wait_until="domcontentloaded")

            after = bs.frame("cdp2")

            assert after["ok"] is True, after
            # the poll read the document, not Playwright's cache of it
            assert after["url"].endswith("after-the-plugin.html"), after
            assert after["title"] == "after-the-plugin"
            assert after["png"] != before["png"], "the panel was handed the stale frame"
        finally:
            other.close()


def test_a_burst_of_polls_inside_the_ttl_renders_once(tmp_path):
    """The cache still earns its place: the panel polls faster than it needs a new picture, and a
    tick inside the TTL must not cost a render."""
    bs.open_session(session_id="cdp3")
    bs.navigate("cdp3", _page(tmp_path, "ttl-page").as_uri())

    first = bs.frame("cdp3")
    second = bs.frame("cdp3")

    assert first["ok"] and second["ok"]
    assert second["captured_at"] == first["captured_at"]


def test_back_returns_to_the_previous_page(tmp_path):
    first = _page(tmp_path, "first-page")
    second = _page(tmp_path, "second-page")
    bs.open_session(session_id="b3")

    bs.navigate("b3", first.as_uri())
    bs.navigate("b3", second.as_uri())
    assert bs.snapshot("b3")["title"] == "second-page"

    went_back = bs.back("b3")

    assert went_back["ok"] is True
    assert bs.snapshot("b3")["title"] == "first-page"


def test_the_same_id_is_one_browser(tmp_path):
    first = bs.open_session(session_id="b4")
    second = bs.open_session(session_id="b4")

    assert first["ok"] and second["ok"]
    assert second.get("reused") is True
    assert len(bs.list_sessions()) == 1


def test_unknown_and_closed_sessions_are_reported_not_raised(tmp_path):
    unknown = bs.navigate("nope", "https://example.com")

    assert unknown["ok"] is False and "unknown browser session" in unknown["error"]

    bs.open_session(session_id="b5")
    bs.close_session("b5")
    after_close = bs.navigate("b5", "https://example.com")

    assert after_close["ok"] is False
    assert after_close["error"]


def test_a_bad_url_is_refused_without_killing_the_session(tmp_path):
    bs.open_session(session_id="b6")

    empty = bs.navigate("b6", "   ")

    assert empty["ok"] is False and "url is required" in empty["error"]
    # the session still works
    assert bs.navigate("b6", _page(tmp_path).as_uri())["ok"] is True


def test_close_all_stops_every_browser():
    bs.open_session(session_id="b7")
    bs.open_session(session_id="b8")

    assert bs.close_all() == 2
    assert bs.list_sessions() == []


def test_a_window_is_opened_when_asked(tmp_path):
    """Option A: the user gets a browser they can really use, not only a picture of one.

    `headless=False` overrides the suite-wide env var, so this is a real window on a machine
    that has a desktop; where none exists the session says so instead of failing.
    """
    opened = bs.open_session(session_id="win1", headless=False)
    try:
        if not opened.get("headed"):
            pytest.skip(f"no desktop here: {opened.get('window_note') or 'no window'}")
        assert opened["ok"] is True and opened["headed"] is True
        assert opened["headless"] is False
        assert bs.navigate("win1", _page(tmp_path).as_uri())["ok"] is True
    finally:
        bs.close_session("win1")


def test_a_machine_without_a_desktop_falls_back_to_headless(monkeypatch):
    """A server or a CI box must still give the agent a browser — and a reason to report."""
    # The suite-wide env var would force headless before the window is even attempted; this test
    # is about the *attempt* failing.
    monkeypatch.delenv("OPENSQUAD_BROWSER_HEADLESS", raising=False)

    class _FakePage:
        def set_default_timeout(self, *_args, **_kwargs):
            return None

    def _no_window(self, *, headless):
        if not headless:
            raise RuntimeError("no display available")
        self._page = _FakePage()
        self._context = None
        self.headless = headless

    monkeypatch.setattr(bs.BrowserSession, "_start_context", _no_window)

    opened = bs.open_session(session_id="nodisp", headless=False)

    assert opened["ok"] is True, opened
    assert opened["headed"] is False
    assert "cannot show a window" in opened["window_note"]


def test_the_profile_is_persistent(tmp_path):
    """Logins survive a restart: that is why the session does not use a throwaway profile."""
    opened = bs.open_session(session_id="prof")

    assert opened["ok"] is True
    profile = Path(opened["profile_dir"])
    bs.close_session("prof")

    assert profile.is_dir()
    assert any(profile.iterdir()), "the profile was never written"


def test_the_env_var_keeps_a_suite_headless(monkeypatch):
    monkeypatch.setenv("OPENSQUAD_BROWSER_HEADLESS", "1")

    opened = bs.open_session(session_id="envless")

    assert opened["ok"] is True
    assert opened["headed"] is False


def test_imported_cookies_reach_the_profile_the_agent_uses(tmp_path, monkeypatch):
    """The point of the import: the cookies live in the one session both sides drive.

    Written through the context, so this is also the proof that a locked profile is not a
    blocker — the panel never has to close the browser to hand it cookies.
    """
    monkeypatch.setenv("OPENSQUAD_WORKSPACE", str(tmp_path))
    assert bs.open_session(session_id="cookies", headless=True)["ok"] is True
    try:
        result = bs.add_cookies("cookies", [{"name": "sid", "value": "abc", "domain": "example.com", "path": "/"}])

        assert result["ok"] is True, result
        assert result["added"] == 1, result
        session = bs._get("cookies")
        stored = session._call(lambda: session._context.cookies())
        match = [c for c in stored if c.get("name") == "sid"]
        assert match and match[0].get("value") == "abc", stored

        # One unusable entry is reported, not fatal: the rest of an export must still land.
        bad = bs.add_cookies("cookies", [{"value": "no name", "domain": "example.com"}])
        assert bad["ok"] is True, bad
        assert bad["added"] == 0
        assert bad["failed"], "a cookie Chromium refused has to be named"
    finally:
        bs.close_session("cookies")


def test_user_can_take_over_and_give_the_same_page_back(tmp_path, monkeypatch):
    """Exercise the real page and action queue, including replay after a lost HTTP reply."""
    monkeypatch.setenv("OPENSQUAD_WORKSPACE", str(tmp_path))
    sid = "agent-control"
    owner = "a" * 32
    other = "b" * 32
    assert bs.open_session(session_id=sid, headless=True)["ok"]
    nav = bs.navigate(sid, _page(tmp_path).as_uri())
    old_ref = next(e["ref"] for e in nav["elements"] if e["role"] == "textbox")
    assert bs.panel_control(sid, "take", owner)["control"]["mine"]
    assert bs.panel_control(sid, "take", other)["code"] == "occupied"
    hidden = bs.frame(sid)
    assert hidden["control"]["paused"] and not ({"png", "jpeg", "url", "title"} & hidden.keys())
    assert bs.snapshot(sid)["code"] == "user_in_control"
    assert bs.screenshot(sid)["code"] == "user_in_control"
    assert bs.navigate(sid, "https://example.invalid")["code"] == "user_in_control"
    assert bs.close_session(sid)["code"] == "user_in_control"
    assert bs.plugin(sid, {"op": "begin", "reading": True})["code"] == "user_in_control"
    frame = bs.frame(sid, owner=owner)
    assert base64.b64decode(frame["jpeg"]).startswith(b"\xff\xd8")
    assert frame["active_tab"] == nav["active_tab"]
    session = bs._get(sid)

    def center(selector):
        return session._call(
            lambda: session._page.locator(selector).evaluate(
                "el => {const r=el.getBoundingClientRect(); return {x:r.x+r.width/2, y:r.y+r.height/2}}"
            )
        )

    body = {
        "owner": owner,
        "sequence": 1,
        "document_id": frame["document_id"],
        "frame_id": frame["frame_id"],
        "events": [
            {"kind": "click", **center("#box")},
            {"kind": "text", "text": "用户输入"},
            {"kind": "key", "key": "End"},
            {"kind": "click", **center("#go")},
        ],
    }
    assert bs.panel_input(sid, {**body, "owner": other})["code"] == "lost_control"
    sent = bs.panel_input(sid, body)
    assert sent["ok"] and sent["frame_id"] != frame["frame_id"]
    assert bs.panel_input(sid, body)["code"] == "duplicate"
    resized = bs.panel_input(sid, {**body, "sequence": 2, "events": [{"kind": "resize", "width": 390, "height": 665}]})
    assert resized["viewport"] == {"width": 390, "height": 665}
    assert resized["document_id"] != sent["document_id"]
    assert bs.panel_input(sid, {**body, "sequence": 3})["code"] == "stale_document"
    assert bs.panel_control(sid, "release", other)["code"] == "lost_control"
    assert bs.panel_control(sid, "release", owner)["ok"]
    assert bs.panel_input(sid, {**body, "sequence": 2})["code"] == "lost_control"
    assert bs.click(sid, selector="#go")["code"] == "refresh_required"
    fresh = bs.snapshot(sid)
    assert fresh["text"].count("用户输入") == 1
    assert fresh["viewport"] == resized["viewport"]
    assert "Stale" in bs.type_text(sid, "", "oops", ref=old_ref)["error"]
    assert bs.type_text(sid, "#box", "agent")["ok"]
    assert "agent" in bs.click(sid, selector="#go")["text"]


def test_shared_tabs_follow_popups_and_reject_input_to_the_previous_document(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSQUAD_WORKSPACE", str(tmp_path))
    sid = "agent-tabs"
    owner = "c" * 32
    assert bs.open_session(session_id=sid, headless=True)["ok"]
    detail = _page(tmp_path, "details")
    start = tmp_path / "start.html"
    start.write_text(f'<title>start</title><a href="{detail.name}" target="_blank">Open</a>', encoding="utf-8")
    first = bs.navigate(sid, start.as_uri())
    second = bs.click(sid, ref=first["elements"][0]["ref"])
    assert second["title"] == "details" and second["tab_count"] == 2
    assert bs.frame(sid)["active_tab"] == second["active_tab"] != first["active_tab"]
    lease = bs.plugin(sid, {"op": "begin", "target": True})
    assert lease["index"] == 1 and lease["target_id"]
    assert bs.panel_control(sid, "take", owner)["code"] == "busy"
    assert bs.plugin(sid, {"op": "end", "reservation": lease["reservation"]})["ok"]
    assert bs.panel_control(sid, "take", owner)["ok"]
    old = bs.frame(sid, owner=owner)
    base = {"owner": owner, "document_id": old["document_id"]}
    current = bs.panel_input(sid, {**base, "sequence": 1, "events": [{"kind": "tab", "tab": first["active_tab"]}]})
    assert current["title"] == "start" and current["document_id"] != old["document_id"]
    stale = bs.panel_input(sid, {**base, "sequence": 2, "events": [{"kind": "click", "x": 10, "y": 10}]})
    assert stale["code"] == "stale_document"
    assert bs.panel_control(sid, "release", owner)["ok"]
    assert bs.snapshot(sid)["title"] == "start"
    closed = bs.tabs(sid, "close", first["active_tab"])
    assert closed["title"] == "details" and closed["tab_count"] == 1


def test_structured_controls_survive_unrelated_updates_and_fail_closed_on_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSQUAD_WORKSPACE", str(tmp_path))
    sid = "agent-controls"
    assert bs.open_session(session_id=sid, headless=True)["ok"]
    path = tmp_path / "controls.html"
    path.write_text(
        """
    <input aria-label="query"><input type="password" value="do-not-echo">
    <button aria-label="filters" onclick="this.setAttribute('aria-expanded','true')"></button>
    <button onclick="out.value='first'">Open</button><button onclick="out.value='second'">Open</button>
    <select aria-label="choice"><option>A</option><option>B</option></select>
    <output id="out"></output><button onclick="setTimeout(()=>out.value='ready',100)">Later</button>
    <div id="shadow"></div><script>
    shadow.attachShadow({mode:'open'}).innerHTML='<button onclick="out.value=42">Shadow button</button>';
    </script>
    <iframe srcdoc="<input aria-label='inner'>"></iframe><div style="height:2000px"></div>
    """,
        encoding="utf-8",
    )
    assert bs.navigate(sid, path.as_uri())["ok"]
    snap = bs.snapshot(sid)
    assert "do-not-echo" not in str(snap)
    elements = snap["elements"]
    refs = {e["name"]: e["ref"] for e in elements}
    assert set(refs) >= {"query", "Open", "choice", "filters", "inner", "Shadow button"}
    assert "Ambiguous" in bs.click(sid, selector="button:has-text('Open')")["error"]
    assert bs.type_text(sid, "", "input", ref=refs["query"])["ok"]
    assert bs.type_text(sid, "", "inside", ref=refs["inner"])["ok"]
    assert "second" in bs.click(sid, ref=refs["Open"])["text"]
    assert bs.select(sid, refs["choice"], "B")["ok"]
    assert bs.snapshot(sid, "choice")["elements"][0]["selected"] == "B"
    assert bs.click(sid, ref=refs["filters"])["ok"]
    assert bs.snapshot(sid, "filter")["elements"][0]["expanded"] == "true"
    assert "42" in bs.click(sid, ref=refs["Shadow button"])["text"]
    assert bs.click(sid, ref=refs["Later"])["ok"]
    assert "ready" in bs.wait(sid, text="ready")["text"]
    session = bs._get(sid)
    session._call(
        lambda: session._page.evaluate(
            "() => document.querySelectorAll('button').forEach(el => el.replaceWith(el.cloneNode(true)))"
        )
    )
    assert "Stale" in bs.click(sid, ref=refs["Open"])["error"]
    assert "ready" in bs.snapshot(sid)["text"]
    assert bs.scroll(sid, 450)["scroll"]["y"] > 0
    assert not bs.click(sid, x=-1, y=100)["ok"]


def test_full_page_screenshot_cannot_change_panel_size_or_force_repeated_downloads(tmp_path, monkeypatch):
    import struct

    monkeypatch.setenv("OPENSQUAD_WORKSPACE", str(tmp_path))
    sid = "agent-size"
    assert bs.open_session(session_id=sid, headless=True)["ok"]
    path = tmp_path / "long.html"
    path.write_text('<div style="height:2500px">long</div>', encoding="utf-8")
    bs.navigate(sid, path.as_uri())
    full = bs.screenshot(sid, full_page=True)
    frame = bs.frame(sid)
    assert struct.unpack(">II", base64.b64decode(full["png"])[16:24])[1] >= 2500
    assert struct.unpack(">II", base64.b64decode(frame["png"])[16:24]) == (1280, 800)
    monkeypatch.setattr(bs, "FRAME_TTL_S", 0)
    again = bs.frame(sid, known=frame["frame_id"])
    assert again["unchanged"] and "png" not in again and "jpeg" not in again
    assert again["title"] == "" and again["document_id"] == frame["document_id"]


def test_take_interrupts_wait_and_guard_tracks_only_the_clicked_target(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("OPENSQUAD_WORKSPACE", str(tmp_path))
    sid, owner = "agent-live-target", "c" * 32
    assert bs.open_session(session_id=sid, headless=True)["ok"]
    try:
        bs.navigate(sid, _page(tmp_path).as_uri())
        session = bs._get(sid)
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(bs.wait, sid, "absent-message", "", 5000)
            time.sleep(0.2)
            start = time.monotonic()
            assert bs.panel_control(sid, "take", owner)["ok"]
            assert time.monotonic() - start < 2.5
            assert waiting.result()["code"] == "user_in_control"

        def evaluate(script):
            return session._call(lambda: session._page.evaluate(script))

        evaluate("""document.body.innerHTML = '<button style="width:200px;height:100px">First</button><p>ok</p>'""")
        frame = bs.frame(sid, owner=owner)
        body = {
            "owner": owner,
            "sequence": 1,
            "document_id": frame["document_id"],
            "frame_id": frame["frame_id"],
            "events": [{"kind": "click", "x": 60, "y": 40}],
        }
        evaluate(
            """document.querySelector("button").outerHTML = '<button style="width:200px;height:100px" onclick="document.title=1">Second</button>'"""
        )
        assert bs.panel_input(sid, body)["code"] == "stale_target"
        assert evaluate("document.title") != "1"
        current = bs.frame(sid, owner=owner)
        evaluate("""document.querySelector('p').textContent = 'changed'""")
        assert bs.panel_input(sid, {**body, "sequence": 2, "frame_id": current["frame_id"]})["ok"]
        assert evaluate("document.title") == "1"

        original = session._page.screenshot

        def swap_during_capture(**kwargs):
            pixels = original(**kwargs)
            session._page.evaluate("""document.querySelector('button').outerHTML =
                '<button style="width:200px;height:100px" onclick="document.title=2">Third</button>'""")
            return pixels

        session._call(lambda: setattr(session, "frame_at", 0))
        monkeypatch.setattr(session._page, "screenshot", swap_during_capture)
        evaluate("document.querySelector('button').textContent='Changed before capture'")
        latest = bs.frame(sid, owner=owner)
        assert bs.panel_input(sid, {**body, "sequence": 3, "frame_id": latest["frame_id"]})["code"] == "stale_target"
        assert evaluate("document.title") == "1"
    finally:
        bs.panel_control(sid, "release", owner)
        bs.close_session(sid)
