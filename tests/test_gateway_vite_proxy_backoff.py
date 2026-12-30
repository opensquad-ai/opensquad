"""The Vite proxy must not turn a dead dev server into a probe storm.

Measured on 2026-10-31: the Vite dev server (127.0.0.1:5173) went down at 15:23
and the gateway logged **265** "unreachable — serving built dist/ fallback"
warnings in five minutes. Each one built a brand-new `httpx.AsyncClient` and
never closed the previous one. Over the same window the gateway stopped
answering WebSocket handshakes (10s timeout, four attempts in a row) and stopped
returning keepalive pongs, so every agent's bridge dropped, the Launcher tunnel
dropped for 16s, and `im.send_message` failed with "Max retries exceeded". The
storm and the outage started and ended together.

These lock the shape of the fix: one client, one probe per cooldown window.
"""

from __future__ import annotations

import pathlib
import re

MAIN = pathlib.Path(__file__).resolve().parents[1] / "src" / "opensquad" / "gateway" / "backend" / "app" / "main.py"


def _src() -> str:
    return MAIN.read_text(encoding="utf-8")


def _vite_block() -> str:
    """The `if _VITE_AVAILABLE:` proxy section only."""
    src = _src()
    start = src.index("if _VITE_AVAILABLE:")
    end = src.index("elif os.path.exists(FRONTEND_DIST):", start)
    return src[start:end]


def test_the_client_is_built_once_not_once_per_failed_request():
    block = _vite_block()
    builds = re.findall(r"_vite_client\s*=\s*_httpx\.AsyncClient\(", block)
    assert len(builds) == 1, (
        "the proxy rebuilds its httpx client inside the failure path again — "
        f"that leaked one connection pool per static asset ({len(builds)} construction sites)"
    )


def test_a_known_down_vite_is_not_re_probed_on_every_asset():
    block = _vite_block()
    assert "_vite_down_until" in block, "the probe cooldown was removed"
    assert re.search(
        r"if time\.monotonic\(\) < _vite_down_until:\s*\n\s*return await _serve_dist_response\(path\)",
        block,
    ), "requests no longer short-circuit to dist/ while Vite is known down"


def test_the_cooldown_is_armed_on_connection_failure():
    block = _vite_block()
    assert re.search(
        r"_vite_down_until\s*=\s*time\.monotonic\(\)\s*\+\s*_VITE_PROBE_COOLDOWN_S",
        block,
    ), "the failure path stopped arming the cooldown, so the next asset probes again"


def test_a_slow_vite_is_not_treated_as_a_dead_vite():
    # Right after a restart Vite answers 200 but takes >10s to compile the first
    # module a page asks for. Treating that as "down" armed the cooldown and
    # served the STALE dist/ build to someone whose dev server was merely busy.
    # Only a failed *connect* means gone; a timeout is a 504 and no cooldown.
    block = _vite_block()
    connect_branch = re.search(
        r"except \(_httpx\.ConnectError, _httpx\.ConnectTimeout\) as exc:(.*?)(?:\n        except |\Z)",
        block,
        re.S,
    )
    assert connect_branch, "the connect-failure branch disappeared"
    assert "_vite_down_until = time.monotonic() + _VITE_PROBE_COOLDOWN_S" in connect_branch.group(1)

    timeout_branch = re.search(
        r"except \(_httpx\.TimeoutException, _httpx\.NetworkError, TimeoutError\) as exc:(.*?)(?:\n        except |\Z)",
        block,
        re.S,
    )
    assert timeout_branch, "the slow-Vite branch disappeared"
    body = timeout_branch.group(1)
    assert "_vite_down_until" not in body, "a timeout still arms the cooldown"
    assert "status_code=504" in body, "a timeout no longer answers 504"
    assert "_serve_dist_response" not in body, "a timeout still falls back to the stale dist build"


def test_the_fallback_is_shared_by_both_paths():
    # One implementation of "answer from dist/" — otherwise the cooldown path
    # and the failure path drift (they used to be two copies of the same block).
    block = _vite_block()
    assert block.count("async def _serve_dist_response(") == 1
    assert block.count("return await _serve_dist_response(path)") == 2, (
        "expected exactly two call sites: the cooldown short-circuit and the failure path"
    )


def test_gateway_owned_prefixes_never_reach_the_proxy():
    # Two distinct disasters live here:
    #   ai-ws/*  — the catch-all shadows @app.websocket(), so agent registration
    #              gets an HTML page instead of an upgrade;
    #   api/*    — vite.config.ts proxies /api straight back to this gateway, so
    #              an unmatched API path ping-pongs until the pool empties and
    #              the event loop stalls (891 rebuilds on 2026-10-31).
    block = _vite_block()
    guard = re.search(r"if path\.startswith\(\(([^)]*)\)\)", block)
    assert guard, "the owned-prefix guard disappeared"
    prefixes = {p.strip().strip('"') for p in guard.group(1).split(",") if p.strip()}
    assert {"ai-ws/", "ai-web/", "api/", "uploads/"} <= prefixes, prefixes


def test_a_forwarded_request_is_marked_so_it_cannot_bounce_back():
    block = _vite_block()
    assert '_VITE_FORWARD_MARK = "x-opensquad-vite-forward"' in block
    # Stamped on the way out…
    assert 'forward_headers[_VITE_FORWARD_MARK] = "1"' in block
    # …and refused on the way in, so an unknown prefix still cannot loop.
    assert 'if request.headers.get(_VITE_FORWARD_MARK) == "1":' in block
    assert "Proxy loop detected" in block
