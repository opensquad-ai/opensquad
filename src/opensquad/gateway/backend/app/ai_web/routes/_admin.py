"""Admin Management API -- proxy to launcher.py and related endpoints.
Extracted from routes.py."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time

import httpx
from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from app.api import get_current_user_dep
from app.http_clients import close_shared_http_clients, get_local_http_client
from app.models import User
from opensquad.system_config import syscfg
from opensquad.utils import blocking_io

from .. import model_preset_service
from ..registry import registry
from ..websocket import launcher_handler

logger = logging.getLogger(__name__)
_REPO_ROOT = syscfg.project_root()


def _get_shared_client(timeout: float = 5.0, **_: object) -> httpx.AsyncClient:
    """Launcher HTTP fallback — shared loopback client (timeout is per-request)."""
    return get_local_http_client()


def _launcher_http_error(resp: httpx.Response) -> str:
    """Best-effort error string from a launcher HTTP response body."""
    try:
        data = resp.json()
    except Exception:
        text = (resp.text or "").strip()
        return text[:500] if text else f"Launcher returned {resp.status_code}"
    if isinstance(data, dict):
        err = data.get("error") or data.get("detail")
        if err:
            return str(err)
    return f"Launcher returned {resp.status_code}"


async def close_shared_http_client() -> None:
    """Close shared gateway httpx clients (call from FastAPI lifespan shutdown)."""
    await close_shared_http_clients()


def _launcher_url() -> str:
    """Lazy access to launcher URL (not evaluated at import time)."""
    return syscfg.launcher_url()


admin_router = APIRouter()  # prefix comes from main router include

# ============================================================
# Admin Management API — proxy to launcher.py :9600
# ============================================================

# Short-TTL cache for slow-but-readonly launcher endpoints. Every frontend
# click fans out browser -> gateway -> launcher -> agent; these endpoints are
# polled or re-opened constantly and their payloads change slowly, so cache
# them at the gateway to cut the fan-out. Key = path + sorted query params.
_PROXY_GET_CACHE_TTL_S = 5.0
_PROXY_GET_CACHE_MAX = 64
_PROXY_GET_CACHE: dict[str, tuple[float, dict]] = {}
_PROXY_GET_CACHEABLE_PREFIXES = (
    "/api/runtime/list",
    "/api/workspace/list",
    "/api/agents/",  # fs/tree, fs/list, fs/changed, fs/session-changes ...
)
# Sub-paths of a cacheable prefix that must never be cached. The git routes live
# under `/api/agents/` but are polled by the status bar while the user then
# switches branch, stages or commits: a 5s-stale answer looks like the click did
# nothing, and the next poll would paper over the real state.
_PROXY_GET_UNCACHEABLE_SUBSTRINGS = ("/git/",)


def _proxy_cacheable(path: str) -> bool:
    """Whether this GET path may be served from the short-TTL cache."""
    if not path.startswith(_PROXY_GET_CACHEABLE_PREFIXES):
        return False
    return not any(fragment in path for fragment in _PROXY_GET_UNCACHEABLE_SUBSTRINGS)


def _proxy_cache_key(path: str, params: dict | None) -> str:
    if params:
        from urllib.parse import urlencode

        return f"{path}?{urlencode(sorted(params.items()))}"
    return path


def _proxy_cache_get(path: str, params: dict | None) -> dict | None:
    if not _proxy_cacheable(path):
        return None
    key = _proxy_cache_key(path, params)
    entry = _PROXY_GET_CACHE.get(key)
    if entry is None:
        return None
    expires_at, result = entry
    if expires_at <= time.monotonic():
        _PROXY_GET_CACHE.pop(key, None)
        return None
    return result


def _proxy_cache_set(path: str, params: dict | None, result: dict) -> None:
    if not _proxy_cacheable(path):
        return
    if len(_PROXY_GET_CACHE) >= _PROXY_GET_CACHE_MAX:
        now = time.monotonic()
        expired = [k for k, (exp, _) in _PROXY_GET_CACHE.items() if exp <= now]
        for k in expired:
            _PROXY_GET_CACHE.pop(k, None)
        if len(_PROXY_GET_CACHE) >= _PROXY_GET_CACHE_MAX:
            _PROXY_GET_CACHE.clear()
    _PROXY_GET_CACHE[_proxy_cache_key(path, params)] = (time.monotonic() + _PROXY_GET_CACHE_TTL_S, result)


async def _proxy_get(
    path: str,
    params: dict | None = None,
    launcher_url: str | None = None,
    *,
    http_only: bool = False,
    timeout: float = 5.0,
) -> dict:
    """GET proxy to launcher — prefer WS tunnel, fallback to HTTP.

    Read-only slow endpoints (runtime list, workspace list, agent fs/*) are
    cached for ``_PROXY_GET_CACHE_TTL_S`` seconds at the gateway so polling /
    re-opening them does not fan out to launcher/agent on every click.
    """
    cached = _proxy_cache_get(path, params)
    if cached is not None:
        return cached
    _url = _launcher_url()
    # WS tunnel: no inbound port needed on home machine
    if not http_only and launcher_url is None and launcher_handler.has_connections():
        node_id = launcher_handler.get_any_node_id()
        full_path = path
        if params:
            from urllib.parse import urlencode

            full_path = f"{path}?{urlencode(params)}"
        try:
            result = await launcher_handler.rpc(node_id, "GET", full_path, timeout=timeout)
            _proxy_cache_set(path, params, result)
            return result
        except HTTPException:
            raise
        except Exception:
            pass  # Fall through to HTTP fallback
    # No explicit launcher_url and WS tunnel not connected; raise error directly (no HTTP fallback needed)
    if launcher_url is None and not _url:
        raise HTTPException(503, "Launcher WS tunnel not connected yet. Please wait for Launcher to register.")
    # HTTP fallback (same-machine or explicit launcher_url override)
    base = launcher_url or _url
    if not base:
        raise HTTPException(503, "Launcher not available (no WS tunnel and no HTTP URL configured)")
    try:
        client = _get_shared_client(timeout=timeout)
        resp = await client.get(f"{base}{path}", params=params, timeout=timeout)
        if resp.status_code >= 400:
            raise HTTPException(resp.status_code, _launcher_http_error(resp))
        result = resp.json()
        _proxy_cache_set(path, params, result)
        return result
    except httpx.ConnectError:
        raise HTTPException(502, f"Launcher is not running (cannot connect to {base})")
    except httpx.TimeoutException as e:
        # An httpx timeout stringifies to "", so the caller ended up displaying a bare
        # "Launcher proxy error" with no cause. Name the type, the window and the path.
        raise HTTPException(504, f"Launcher timed out after {timeout:g}s: {type(e).__name__} ({path})")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Launcher proxy error: {type(e).__name__}: {e} ({path})")


async def _proxy_post(
    path: str, json: dict | None = None, launcher_url: str | None = None, *, timeout: float = 5.0
) -> dict:
    """POST proxy to launcher — prefer WS tunnel, fallback to HTTP"""
    _url = _launcher_url()
    if launcher_url is None and launcher_handler.has_connections():
        node_id = launcher_handler.get_any_node_id()
        try:
            return await launcher_handler.rpc(node_id, "POST", path, body=json, timeout=timeout)
        except Exception:
            pass  # Fall through to HTTP fallback
    if launcher_url is None and not _url:
        raise HTTPException(503, "Launcher WS tunnel not connected yet. Please wait for Launcher to register.")
    base = launcher_url or _url
    if not base:
        raise HTTPException(503, "Launcher not available (no WS tunnel and no HTTP URL configured)")
    try:
        client = _get_shared_client(timeout=timeout)
        resp = await client.post(f"{base}{path}", json=json, timeout=timeout)
        if resp.status_code >= 400:
            raise HTTPException(resp.status_code, _launcher_http_error(resp))
        return resp.json()
    except httpx.ConnectError:
        raise HTTPException(502, f"Launcher is not running (cannot connect to {base})")
    except httpx.TimeoutException as e:
        raise HTTPException(504, f"Launcher timed out after {timeout:g}s: {type(e).__name__} ({path})")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Launcher proxy error: {type(e).__name__}: {e} ({path})")


async def _proxy_put(
    path: str, json_body: dict | None = None, launcher_url: str | None = None, *, http_only: bool = False
) -> dict:
    """PUT proxy to launcher — prefer WS tunnel, fallback to HTTP"""
    _url = _launcher_url()
    if not http_only and launcher_url is None and launcher_handler.has_connections():
        node_id = launcher_handler.get_any_node_id()
        try:
            return await launcher_handler.rpc(node_id, "PUT", path, body=json_body, timeout=5.0)
        except Exception:
            pass
    if launcher_url is None and not _url:
        raise HTTPException(503, "Launcher WS tunnel not connected yet. Please wait for Launcher to register.")
    base = launcher_url or _url
    if not base:
        raise HTTPException(503, "Launcher not available (no WS tunnel and no HTTP URL configured)")
    try:
        client = _get_shared_client(timeout=5.0)
        resp = await client.put(f"{base}{path}", json=json_body, timeout=5.0)
        if resp.status_code >= 400:
            raise HTTPException(resp.status_code, _launcher_http_error(resp))
        return resp.json()
    except httpx.ConnectError:
        raise HTTPException(502, f"Launcher is not running (cannot connect to {base})")
    except httpx.TimeoutException as e:
        raise HTTPException(504, f"Launcher timed out after 5s: {type(e).__name__} ({path})")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Launcher proxy error: {type(e).__name__}: {e} ({path})")


async def _proxy_delete(path: str, launcher_url: str | None = None) -> dict:
    """DELETE proxy to launcher — prefer WS tunnel, fallback to HTTP"""
    _url = _launcher_url()
    if launcher_url is None and launcher_handler.has_connections():
        node_id = launcher_handler.get_any_node_id()
        try:
            return await launcher_handler.rpc(node_id, "DELETE", path, timeout=5.0)
        except HTTPException:
            raise
        except Exception:
            pass
    if launcher_url is None and not _url:
        raise HTTPException(503, "Launcher WS tunnel not connected yet. Please wait for Launcher to register.")
    base = launcher_url or _url
    if not base:
        raise HTTPException(503, "Launcher not available (no WS tunnel and no HTTP URL configured)")
    try:
        client = _get_shared_client(timeout=5.0)
        resp = await client.delete(f"{base}{path}", timeout=5.0)
        if resp.status_code >= 400:
            raise HTTPException(resp.status_code, _launcher_http_error(resp))
        return resp.json()
    except httpx.ConnectError:
        raise HTTPException(502, f"Launcher is not running (cannot connect to {base})")
    except httpx.TimeoutException as e:
        raise HTTPException(504, f"Launcher timed out after 5s: {type(e).__name__} ({path})")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Launcher proxy error: {type(e).__name__}: {e} ({path})")


@admin_router.get("/admin/agents")
async def admin_list_agents(current_user: User = Depends(get_current_user_dep)):
    """
    Admin panel - Get all Agent list
    Merge launcher process status + Gateway registry online status
    """
    data = await _proxy_get("/api/agents")
    launcher_agents = data.get("agents", [])

    # Get online Agent info from Gateway registry
    registry_agents = registry.list_agents()
    registry_map = {a.agent_id: a for a in registry_agents}

    def _match_registry(agent_id: str, dir_name: str):
        """Match launcher id/dir to registry key (agent305 ↔ agent305-001)."""
        for key in (agent_id, dir_name):
            if key and key in registry_map:
                return registry_map.pop(key)
        for key in (agent_id, dir_name):
            if not key:
                continue
            for rid, reg in list(registry_map.items()):
                if rid.startswith(key + "-") or rid.rsplit("-", 1)[0] == key:
                    return registry_map.pop(rid)
        return None

    # Merge info
    merged = []
    for agent in launcher_agents:
        dir_name = agent.get("dir_name", "")
        agent_id = agent.get("agent_id", dir_name)
        reg = _match_registry(agent_id, dir_name)

        # launcher returns alive: bool, convert to status string expected by frontend
        is_alive = agent.get("alive", False)
        if is_alive:
            process_status = "running"
        elif agent.get("should_run", False):
            process_status = "crashed"
        else:
            process_status = "stopped"

        # agent_type / description may be at top level or inside config sub-object
        agent_config = agent.get("config", {})
        agent_type = agent.get("agent_type") or agent_config.get("agent_type", "general")
        description = agent.get("description") or agent_config.get("description", "")
        # Localized description overrides — fall back to ``description`` when
        # a specific language is missing. Mirrors the plugin-market pattern
        # (`description_zh` / `description_en`) so the agent panel can show
        # the version that matches the user's interface language.
        description_zh = agent.get("description_zh") or agent_config.get("description_zh") or description
        description_en = agent.get("description_en") or agent_config.get("description_en") or description

        model_cfg = agent_config.get("model", {})
        model_card = agent.get("model_card")
        if not model_card and isinstance(model_cfg, dict):
            model_card = model_cfg.get("_card")
        role_card = agent.get("role_card")
        if not role_card:
            prompt_cfg = agent_config.get("prompt", {})
            if isinstance(prompt_cfg, dict):
                role_card = prompt_cfg.get("role")

        registry_online = reg is not None and reg.status != "offline" if reg else False
        ui_cfg = agent_config.get("ui") if isinstance(agent_config.get("ui"), dict) else {}
        auto_boot = agent.get("auto_start_on_boot")
        if auto_boot is None:
            auto_boot = bool(ui_cfg.get("auto_start_on_boot", False))
        merged.append(
            {
                # launcher process info
                "dir_name": agent.get("dir_name", ""),
                "agent_id": agent_id,
                "agent_name": agent.get("agent_name", ""),
                "agent_type": agent_type,
                "description": description,
                "description_zh": description_zh,
                "description_en": description_en,
                "process_status": process_status,
                "pid": agent.get("pid"),
                "started_at": agent.get("started_at"),
                "restart_count": agent.get("restart_count", 0),
                # registry online info
                "registry_online": registry_online,
                "registry_status": reg.status if reg else "offline",
                "ready": process_status == "running" and registry_online,
                "load_percent": reg.load_percent if reg else 0,
                "today_chats": reg.today_chats if reg else 0,
                # token consumption stats
                "token_stats": agent.get("token_stats"),
                # Group chat account profile (name, avatar)
                "chat_profile": agent.get("chat_profile"),
                # Card assignments (from launcher or config fallback)
                "model_card": model_card,
                "role_card": role_card,
                # Synced with Agent Manager 「设为默认启动」 / CLI autostart
                "auto_start_on_boot": bool(auto_boot),
            }
        )

    # If registry has Agents not tracked by launcher (e.g. started directly via boot.py)
    for agent_id, reg in registry_map.items():
        # Registry agents may or may not carry localized descriptions. Fall
        # back to the base description when a specific language is missing.
        reg_desc = reg.description
        merged.append(
            {
                "dir_name": "",
                "agent_id": reg.agent_id,
                "agent_name": reg.agent_name,
                "agent_type": reg.agent_type,
                "description": reg_desc,
                "description_zh": reg_desc,
                "description_en": reg_desc,
                "process_status": "external",
                "pid": None,
                "started_at": reg.registered_at,
                "restart_count": 0,
                "registry_online": reg.status != "offline",
                "registry_status": reg.status,
                "load_percent": reg.load_percent,
                "today_chats": reg.today_chats,
                "token_stats": None,
                "chat_profile": None,
            }
        )

    return {"agents": merged}


@admin_router.get("/admin/agents/{name}/config")
async def admin_get_config(name: str, current_user: User = Depends(get_current_user_dep)):
    """Get Agent's config.json plus runtime working directory."""
    data = await _proxy_get(f"/api/agents/{name}/config")
    # Runtime working directory used by system tools defaults to workspace root.
    # Expose it so frontend ContextViewer can show the actual execution cwd.
    runtime_cwd = _syscfg.get_workspace()
    if isinstance(data, dict):
        data["runtime_working_directory"] = runtime_cwd
    else:
        data = {"config": data, "runtime_working_directory": runtime_cwd}
    return data


@admin_router.get("/admin/agents/{name}/working-directory")
async def admin_get_working_directory(name: str, current_user: User = Depends(get_current_user_dep)):
    """Get the agent's current session working directory (if set via folder-picker)."""
    return await _proxy_get(f"/api/agents/{name}/working-directory", http_only=True)


@admin_router.put("/admin/agents/{name}/working-directory")
async def admin_set_working_directory(
    name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)
):
    """Set the agent's session-level working directory.

    Writes a ``.session_cwd`` signal file that the agent process picks up
    on the next conversation turn. Takes effect immediately — no restart
    needed.
    """
    return await _proxy_put(f"/api/agents/{name}/working-directory", body, http_only=True)


@admin_router.get("/admin/agents/{name}/web-ui-state")
async def admin_get_web_ui_state(name: str, current_user: User = Depends(get_current_user_dep)):
    """Agent Web workspace chrome + session↔project meta (cross-origin / LAN)."""
    return await _proxy_get(f"/api/agents/{name}/web-ui-state", http_only=True)


@admin_router.put("/admin/agents/{name}/web-ui-state")
async def admin_put_web_ui_state(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Persist Agent Web workspace chrome + session↔project meta on the agent host."""
    return await _proxy_put(f"/api/agents/{name}/web-ui-state", body, http_only=True)


@admin_router.post("/admin/system/pick-directory")
async def admin_pick_directory(
    body: dict | None = Body(None),
    current_user: User = Depends(get_current_user_dep),
):
    """Open a native folder dialog on the Launcher host and return the absolute path.

    Used by Agent Web ``Open Folder`` — browsers cannot read absolute paths from
    ``webkitdirectory``, so the local Launcher must pick the folder.
    """
    # Dialog can stay open for several minutes while the user browses.
    return await _proxy_post("/api/system/pick-directory", body or {}, timeout=600.0)


@admin_router.get("/admin/agents/{name}/fs/list")
async def admin_fs_list(
    name: str,
    path: str = "",
    root: str = "",
    current_user: User = Depends(get_current_user_dep),
):
    """List one directory level under the agent's active project cwd."""
    from urllib.parse import quote

    q = quote(path or "", safe="")
    r = f"&root={quote(root, safe='')}" if root else ""
    return await _proxy_get(f"/api/agents/{name}/fs/list?path={q}{r}", http_only=True)


@admin_router.get("/admin/agents/{name}/fs/tree")
async def admin_fs_tree(
    name: str,
    root: str = "",
    max: int = 10000,
    depth: int | None = None,
    current_user: User = Depends(get_current_user_dep),
):
    """List full project tree (metadata only, capped)."""
    from urllib.parse import quote

    qs = [f"max={int(max) if max else 10000}"]
    if root:
        qs.append(f"root={quote(root, safe='')}")
    if depth:
        qs.append(f"depth={int(depth)}")
    # Full tree walk can take a few seconds on large projects.
    return await _proxy_get(f"/api/agents/{name}/fs/tree?{'&'.join(qs)}", http_only=True, timeout=60.0)


@admin_router.get("/admin/agents/{name}/fs/read")
async def admin_fs_read(
    name: str,
    path: str = "",
    root: str = "",
    current_user: User = Depends(get_current_user_dep),
):
    """Read a text file or image preview under the agent's project cwd."""
    from urllib.parse import quote

    q = quote(path or "", safe="")
    r = f"&root={quote(root, safe='')}" if root else ""
    # Images may be several MB as base64 — allow a longer proxy window.
    return await _proxy_get(f"/api/agents/{name}/fs/read?path={q}{r}", http_only=True, timeout=30.0)


@admin_router.get("/admin/agents/{name}/fs/changed")
async def admin_fs_changed(
    name: str,
    root: str = "",
    current_user: User = Depends(get_current_user_dep),
):
    """List git-changed files under the project root."""
    from urllib.parse import quote

    r = f"?root={quote(root, safe='')}" if root else ""
    return await _proxy_get(f"/api/agents/{name}/fs/changed{r}", http_only=True)


@admin_router.get("/admin/agents/{name}/fs/session-changes")
async def admin_fs_session_changes(
    name: str,
    root: str = "",
    current_user: User = Depends(get_current_user_dep),
):
    """Session-scoped dirty files + line stats (since last Accept/Commit)."""
    from urllib.parse import quote

    r = f"?root={quote(root, safe='')}" if root else ""
    return await _proxy_get(f"/api/agents/{name}/fs/session-changes{r}", http_only=True)


@admin_router.get("/admin/agents/{name}/fs/session-diff")
async def admin_fs_session_diff(
    name: str,
    path: str = "",
    root: str = "",
    collapse: str = "1",
    current_user: User = Depends(get_current_user_dep),
):
    """Unified diff for one session-changed file. collapse=0 returns full context."""
    from urllib.parse import quote

    q = quote(path or "", safe="")
    r = f"&root={quote(root, safe='')}" if root else ""
    c = f"&collapse={quote(collapse or '1', safe='')}"
    return await _proxy_get(f"/api/agents/{name}/fs/session-diff?path={q}{r}{c}", http_only=True)


@admin_router.post("/admin/agents/{name}/fs/session-diffs")
async def admin_fs_session_diffs(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Batch unified diffs for session-changed files (prefetch)."""
    return await _proxy_post(f"/api/agents/{name}/fs/session-diffs", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/fs/session-changes/commit")
async def admin_fs_session_commit(
    name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/fs/session-changes/commit", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/fs/session-changes/keep")
async def admin_fs_session_keep(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Keep/save one changed file: remove from Changes stats; withdraw still rolls back."""
    return await _proxy_post(f"/api/agents/{name}/fs/session-changes/keep", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/fs/session-changes/keep-all")
async def admin_fs_session_keep_all(
    name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)
):
    """Keep all changed files (same as √ on each); withdraw still rolls back."""
    return await _proxy_post(f"/api/agents/{name}/fs/session-changes/keep-all", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/fs/session-changes/checkpoint")
async def admin_fs_session_checkpoint(
    name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/fs/session-changes/checkpoint", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/fs/session-changes/revert")
async def admin_fs_session_revert(
    name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/fs/session-changes/revert", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/fs/write")
async def admin_fs_write(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    return await _proxy_post(f"/api/agents/{name}/fs/write", body or {}, timeout=30.0)


# ---------------------------------------------------------------------------
# Git (the user's click path; the agent has its own git.* tools)
# ---------------------------------------------------------------------------
#
# Read-only routes are never cached at the gateway (`/git/` is in
# `_PROXY_GET_UNCACHEABLE_SUBSTRINGS`): the status bar polls them and then the
# user acts on what it shows.
#
# The command routes answer 200 with `{"ok": false, "code": ...}` from the
# launcher rather than a 4xx, because `_proxy_*` collapses any non-2xx body into
# one message string — which would throw away the code the UI branches on
# (`dirty_worktree`, `non_fast_forward`, `locked`).


@admin_router.get("/admin/agents/{name}/git/status")
async def admin_git_status(name: str, root: str = "", current_user: User = Depends(get_current_user_dep)):
    """Branch, upstream, ahead/behind and uncommitted counts."""
    from urllib.parse import quote

    r = f"?root={quote(root, safe='')}" if root else ""
    return await _proxy_get(f"/api/agents/{name}/git/status{r}", http_only=True)


@admin_router.get("/admin/agents/{name}/git/branches")
async def admin_git_branches(name: str, root: str = "", current_user: User = Depends(get_current_user_dep)):
    """Local + remote branches with their last commit, for the branch picker."""
    from urllib.parse import quote

    r = f"?root={quote(root, safe='')}" if root else ""
    return await _proxy_get(f"/api/agents/{name}/git/branches{r}", http_only=True)


@admin_router.get("/admin/agents/{name}/git/diff")
async def admin_git_diff(
    name: str,
    path: str = "",
    root: str = "",
    mode: str = "worktree",
    collapse: str = "1",
    current_user: User = Depends(get_current_user_dep),
):
    """Unified diff for one file, shaped like `fs/session-diff` (same viewer)."""
    from urllib.parse import quote

    q = quote(path or "", safe="")
    r = f"&root={quote(root, safe='')}" if root else ""
    m = f"&mode={quote(mode or 'worktree', safe='')}"
    c = f"&collapse={quote(collapse or '1', safe='')}"
    return await _proxy_get(f"/api/agents/{name}/git/diff?path={q}{r}{m}{c}", http_only=True, timeout=30.0)


@admin_router.get("/admin/git/sync/status")
async def admin_git_sync_status(task_id: str = "", current_user: User = Depends(get_current_user_dep)):
    """Poll a fetch/pull/push task started by the routes below."""
    from urllib.parse import quote

    return await _proxy_get(f"/api/git/sync/status?task_id={quote(task_id, safe='')}", http_only=True)


@admin_router.post("/admin/agents/{name}/git/init")
async def admin_git_init(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Initialise a repository in a workspace that is not one yet."""
    return await _proxy_post(f"/api/agents/{name}/git/init", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/git/checkout")
async def admin_git_checkout(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Switch branch (optionally creating it / stashing first)."""
    return await _proxy_post(f"/api/agents/{name}/git/checkout", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/git/branch/delete")
async def admin_git_branch_delete(
    name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/git/branch/delete", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/git/stage")
async def admin_git_stage(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    return await _proxy_post(f"/api/agents/{name}/git/stage", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/git/unstage")
async def admin_git_unstage(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    return await _proxy_post(f"/api/agents/{name}/git/unstage", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/git/discard")
async def admin_git_discard(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Throw away local changes (untracked files need `confirm_untracked`)."""
    return await _proxy_post(f"/api/agents/{name}/git/discard", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/git/commit")
async def admin_git_commit(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Commit the staged index (hooks run)."""
    return await _proxy_post(f"/api/agents/{name}/git/commit", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/git/undo-commit")
async def admin_git_undo_commit(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Undo the last commit when it has not reached a remote."""
    return await _proxy_post(f"/api/agents/{name}/git/undo-commit", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/git/merge/abort")
async def admin_git_merge_abort(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """`git merge --abort` — the way out of a conflicted pull."""
    return await _proxy_post(f"/api/agents/{name}/git/merge/abort", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/git/fetch")
async def admin_git_fetch(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Start a fetch task; poll `/admin/git/sync/status`."""
    return await _proxy_post(f"/api/agents/{name}/git/fetch", body or {}, timeout=15.0)


@admin_router.post("/admin/agents/{name}/git/pull")
async def admin_git_pull(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Start a pull task (divergence is merged; conflicts are reported)."""
    return await _proxy_post(f"/api/agents/{name}/git/pull", body or {}, timeout=15.0)


@admin_router.post("/admin/agents/{name}/git/push")
async def admin_git_push(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Start a push task. Force is only ever `--force-with-lease`."""
    return await _proxy_post(f"/api/agents/{name}/git/push", body or {}, timeout=15.0)


@admin_router.post("/admin/agents/{name}/git/worktree")
async def admin_git_worktree(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Prepare (create or reuse) the workspace's mode-switch worktree.

    `git worktree add` on a large repo can take a while — hence the generous
    timeout versus the instant sync starters above.
    """
    return await _proxy_post(f"/api/agents/{name}/git/worktree", body or {}, timeout=120.0)


@admin_router.post("/admin/agents/{name}/fs/mkdir")
async def admin_fs_mkdir(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    return await _proxy_post(f"/api/agents/{name}/fs/mkdir", body or {}, timeout=15.0)


@admin_router.post("/admin/agents/{name}/fs/delete")
async def admin_fs_delete(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    return await _proxy_post(f"/api/agents/{name}/fs/delete", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/fs/rename")
async def admin_fs_rename(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    return await _proxy_post(f"/api/agents/{name}/fs/rename", body or {}, timeout=15.0)


@admin_router.post("/admin/agents/{name}/fs/reveal")
async def admin_fs_reveal(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    return await _proxy_post(f"/api/agents/{name}/fs/reveal", body or {}, timeout=10.0)


@admin_router.post("/admin/agents/{name}/fs/open-terminal")
async def admin_fs_open_terminal(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    return await _proxy_post(f"/api/agents/{name}/fs/open-terminal", body or {}, timeout=10.0)


# ── The right panel's terminal ──────────────────────────────────────────────
# Hosted by the launcher, not the agent: a terminal is a workspace tool, so it must work with
# the agent stopped (and without an agent-side release). Output is polled — the launcher has no
# push channel — so `read` is a POST that returns everything since the caller's offset.


@admin_router.post("/admin/agents/{name}/terminal/open")
async def admin_terminal_open(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/terminal/open", body or {}, timeout=20.0)


@admin_router.post("/admin/agents/{name}/terminal/write")
async def admin_terminal_write(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/terminal/write", body or {}, timeout=15.0)


@admin_router.post("/admin/agents/{name}/terminal/interrupt")
async def admin_terminal_interrupt(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/terminal/interrupt", body or {}, timeout=15.0)


@admin_router.post("/admin/agents/{name}/terminal/close")
async def admin_terminal_close(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/terminal/close", body or {}, timeout=15.0)


@admin_router.post("/admin/agents/{name}/terminal/read")
async def admin_terminal_read(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/terminal/read", body or {}, timeout=15.0)


@admin_router.post("/admin/agents/{name}/terminal/shells")
async def admin_terminal_shells(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    """The shells this machine has (cmd / PowerShell / pwsh / Git Bash / WSL / zsh / fish…)."""
    return await _proxy_post(f"/api/agents/{name}/terminal/shells", body or {}, timeout=15.0)


# ── The built-in browser ────────────────────────────────────────────────────
# One Playwright session in the launcher, driven by the agent's browser_* tools AND by the
# panel (which shows its frames), so both look at the same page. `frame` is the panel's poll —
# it returns the last captured frame instead of re-rendering on every tick.


@admin_router.post("/admin/agents/{name}/browser/open")
async def admin_browser_open(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/open", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/navigate")
async def admin_browser_navigate(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/navigate", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/back")
async def admin_browser_back(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/back", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/click")
async def admin_browser_click(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/click", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/type")
async def admin_browser_type(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/type", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/press")
async def admin_browser_press(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/press", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/snapshot")
async def admin_browser_snapshot(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/snapshot", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/screenshot")
async def admin_browser_screenshot(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/screenshot", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/frame")
async def admin_browser_frame(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/frame", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/control")
async def admin_browser_control(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/control", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/input")
async def admin_browser_input(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/input", body or {}, timeout=60.0)


@admin_router.post("/admin/agents/{name}/browser/close")
async def admin_browser_close(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    return await _proxy_post(f"/api/agents/{name}/browser/close", body or {}, timeout=30.0)


@admin_router.post("/admin/agents/{name}/browser/cookies/import")
async def admin_browser_cookies_import(
    name: str, body: dict = Body(default={}), current_user: User = Depends(get_current_user_dep)
):
    """Load a cookie export into this agent's browser.

    The panel sends a path (Electron) or the file's text (web build); the launcher parses
    either and injects the cookies into the session's persistent profile, so the agent's
    browser_* tools, the Playwright MCP and the panel's 浏览器 tab share one login. The
    reply echoes the parsed list so the panel can put the same cookies into its own webview.
    A slower window than the other browser routes: an import may have to start the browser.
    """
    return await _proxy_post(f"/api/agents/{name}/browser/cookies/import", body or {}, timeout=90.0)


@admin_router.put("/admin/agents/{name}/config")
async def admin_update_config(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Update Agent's config.json and sync agent_name to the bound account's display name"""
    result = await _proxy_put(f"/api/agents/{name}/config", body)

    # Extract config from body (frontend sends as {"config": {...}})
    cfg = body.get("config", body)
    agent_id = cfg.get("agent_id")
    new_name = cfg.get("agent_name")

    if agent_id and new_name:
        from sqlalchemy import select

        from app.database import AsyncSessionLocal
        from app.models import User as DBUser

        try:
            async with AsyncSessionLocal() as db:
                res = await db.execute(select(DBUser).where(DBUser.id == str(agent_id)))
                bound_user = res.scalar_one_or_none()
                if bound_user and bound_user.name != new_name:
                    bound_user.name = new_name
                    await db.commit()
        except Exception:
            pass  # Sync failure does not affect main flow

    return result


# ============================================================
# Agent avatars — custom upload / reset
# ============================================================
# A custom avatar is a real file under the workspace uploads dir, so the same
# StaticFiles("/uploads") mount already used for chat attachments serves it:
# one URL, one origin, no CDN, and no data-URI bloat in profile.json or in the
# group-chat users row.
_AVATAR_SUBDIR = "agent-avatars"
_AVATAR_MAX_BYTES = 2 * 1024 * 1024
# Content -> extension. The declared filename and MIME type are never trusted:
# the stored extension comes from the bytes, so a ".png" that is really an SVG
# (scriptable) cannot be walked into the served directory.
_AVATAR_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)


def _avatar_slug(name: str) -> str:
    """Agent dir/id -> filename-safe slug ("" when nothing usable survives)."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name or "").strip("-").lower()[:64]


def _agent_avatar_dir(slug: str) -> str:
    """Per-agent avatar directory — cleanup can never reach another agent's file."""
    return os.path.join(syscfg.workspace_uploads_dir(), _AVATAR_SUBDIR, slug)


def _sniff_image_extension(blob: bytes) -> str | None:
    """Extension implied by the content, or None when it is not a still image."""
    for magic, ext in _AVATAR_MAGIC:
        if blob.startswith(magic):
            return ext
    if len(blob) >= 12 and blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    return None


def _decode_avatar_payload(body: dict) -> bytes:
    """Validate an upload body and return the image bytes.

    Raises HTTPException whose detail is shown to the user verbatim, so it has
    to say what is wrong rather than where it was detected.
    """
    if not isinstance(body, dict):
        raise HTTPException(400, "Avatar upload body must be an object")
    encoded = body.get("content")
    if not isinstance(encoded, str) or not encoded.strip():
        raise HTTPException(400, "Missing 'content' (base64 image) in body")
    # Accept a pasted data-URI as well as the bare base64 the UI sends.
    if encoded.startswith("data:"):
        encoded = encoded.split(",", 1)[-1]
    try:
        blob = base64.b64decode(encoded, validate=True)
    except Exception:
        raise HTTPException(400, "Avatar is not valid base64 image data") from None
    if not blob:
        raise HTTPException(400, "Avatar is empty")
    if len(blob) > _AVATAR_MAX_BYTES:
        raise HTTPException(
            400,
            f"Avatar is too large ({len(blob) // 1024} KB; limit {_AVATAR_MAX_BYTES // 1024} KB)",
        )
    if _sniff_image_extension(blob) is None:
        raise HTTPException(400, "Unsupported image format (use PNG, JPEG, WebP or GIF)")
    return blob


def _prune_agent_avatars(slug: str, keep: str = "") -> None:
    """Drop this agent's previous avatar files; never leaves orphans behind."""
    directory = _agent_avatar_dir(slug)
    if not os.path.isdir(directory):
        return
    for entry in os.listdir(directory):
        if entry == keep:
            continue
        try:
            os.remove(os.path.join(directory, entry))
        except OSError:
            logger.debug("[admin] could not remove stale avatar %s/%s", slug, entry)


async def _agent_chat_identity(name: str) -> dict:
    """Resolve an agent dir name to its group-chat account and groups.

    Read-only on purpose: changing an avatar must never provision a chat account
    as a side effect — an agent with no account simply has nothing to sync, and
    the avatar still lands in profile.json.
    """
    agent_id, email = "", ""
    try:
        data = await _proxy_get(f"/api/agents/{name}/config")
        cfg = data.get("config") if isinstance(data, dict) else None
        if not isinstance(cfg, dict):
            cfg = data if isinstance(data, dict) else {}
        group_cfg = cfg.get("group_chat") or {}
        if not isinstance(group_cfg, dict):
            group_cfg = {}
        agent_id = str(cfg.get("agent_id") or "")
        email = str(group_cfg.get("email") or "").strip()
    except Exception:
        logger.debug("[admin] no launcher identity for %s", name, exc_info=True)

    identity = {"agent_id": agent_id, "email": email, "chat_user_id": "", "group_ids": []}
    try:
        from sqlalchemy import select

        from app.auth import get_user_by_email, get_user_by_id
        from app.database import AsyncSessionLocal
        from app.models import group_members

        async with AsyncSessionLocal() as db:
            user = await get_user_by_id(db, agent_id) if agent_id else None
            if user is None and email:
                user = await get_user_by_email(db, email)
            if user is not None:
                identity["chat_user_id"] = str(user.id)
                rows = await db.execute(select(group_members.c.group_id).where(group_members.c.user_id == user.id))
                identity["group_ids"] = [str(row[0]) for row in rows.all()]
    except Exception:
        logger.warning("[admin] could not resolve chat account for %s", name, exc_info=True)
    return identity


async def _store_agent_chat_avatar(identity: dict, avatar: str) -> bool:
    """Write User.avatar for the agent's chat account. True when it changed."""
    chat_user_id = identity.get("chat_user_id") or ""
    if not chat_user_id:
        return False
    try:
        from app.auth import get_user_by_id
        from app.database import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            user = await get_user_by_id(db, chat_user_id)
            if user is None or (user.avatar or "") == avatar:
                return False
            user.avatar = avatar
            await db.commit()
            return True
    except Exception:
        logger.warning("[admin] group-chat avatar sync failed for user %s", chat_user_id, exc_info=True)
        return False


async def _notify_avatar_change(identity: dict, avatar: str) -> int:
    """Push the new avatar to the groups the agent is already visible in.

    The open panes render member avatars from the user map they loaded with the
    group, so without this the picture only appears after a reload.
    """
    chat_user_id = identity.get("chat_user_id") or ""
    group_ids = identity.get("group_ids") or []
    if not chat_user_id or not group_ids:
        return 0
    try:
        from app.websocket import manager as ws_manager

        for group_id in group_ids:
            await ws_manager.broadcast_to_group(
                group_id,
                {"type": "user_updated", "data": {"user_id": chat_user_id, "avatar": avatar}},
            )
        return len(group_ids)
    except Exception:
        logger.debug("[admin] avatar broadcast skipped", exc_info=True)
        return 0


async def _write_agent_profile(name: str, avatar: str) -> dict:
    """Persist the avatar into the agent's profile.json (launcher owns the file)."""
    result = await _proxy_put(f"/api/agents/{name}/profile", {"avatar": avatar})
    if isinstance(result, dict) and isinstance(result.get("profile"), dict):
        return result["profile"]
    return {}


@admin_router.post("/admin/agents/{name}/avatar")
async def admin_upload_agent_avatar(
    name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)
):
    """Set a custom avatar for an agent.

    Three stores have to change together or the avatar desyncs: the image file,
    ``data/profile.json`` (which feeds GET /api/agents → Agent Workstation,
    sidebar, nav shortcuts) and the group-chat user row (group member lists and
    message avatars).

    Body: ``{"filename": "a.png", "content": "<base64>"}`` — JSON rather than
    multipart because apiRequest() always sends Content-Type: application/json,
    and a browser cannot add the multipart boundary under that header.
    """
    blob = _decode_avatar_payload(body)
    extension = _sniff_image_extension(blob)  # not None: validated above
    slug = _avatar_slug(name)
    if not slug:
        raise HTTPException(400, f"Agent name {name!r} has no filename-safe characters")

    directory = _agent_avatar_dir(slug)
    os.makedirs(directory, exist_ok=True)
    # Content-addressed avatar filename, not an integrity check: SHA-256 so no
    # scanner reads the digest as a security control.
    filename = f"{hashlib.sha256(blob).hexdigest()[:12]}{extension}"
    await blocking_io.write_bytes(os.path.join(directory, filename), blob)
    _prune_agent_avatars(slug, keep=filename)

    avatar = f"/uploads/{_AVATAR_SUBDIR}/{slug}/{filename}"
    profile = await _write_agent_profile(name, avatar)
    identity = await _agent_chat_identity(name)
    changed = await _store_agent_chat_avatar(identity, avatar)
    notified = await _notify_avatar_change(identity, avatar) if changed else 0

    logger.info("[admin] avatar set for %s -> %s (chat=%s, groups=%d)", name, avatar, bool(changed), notified)
    return {
        "ok": True,
        "avatar": avatar,
        "profile": profile,
        "chat_user_id": identity.get("chat_user_id") or None,
        "groups_notified": notified,
    }


@admin_router.delete("/admin/agents/{name}/avatar")
async def admin_reset_agent_avatar(name: str, current_user: User = Depends(get_current_user_dep)):
    """Drop the custom avatar and go back to the generated default.

    The default is written out explicitly (a deterministic robot SVG seeded by
    the chat account id — the same value the agent writes on boot) instead of
    left empty: an empty value makes the two surfaces disagree, because the chat
    backfills a bot face for empty agent avatars while the Agent Workstation
    would draw its type icon.
    """
    slug = _avatar_slug(name)
    if slug:
        _prune_agent_avatars(slug)

    identity = await _agent_chat_identity(name)
    seed = identity.get("chat_user_id") or identity.get("agent_id") or name
    from opensquad.avatar_utils import local_bot_avatar_data_uri

    avatar = local_bot_avatar_data_uri(str(seed))
    profile = await _write_agent_profile(name, avatar)
    changed = await _store_agent_chat_avatar(identity, avatar)
    notified = await _notify_avatar_change(identity, avatar) if changed else 0

    logger.info("[admin] avatar reset for %s (chat=%s, groups=%d)", name, bool(changed), notified)
    return {
        "ok": True,
        "avatar": avatar,
        "profile": profile,
        "chat_user_id": identity.get("chat_user_id") or None,
        "groups_notified": notified,
    }


@admin_router.get("/admin/agents/{name}/role")
async def admin_get_role(name: str, current_user: User = Depends(get_current_user_dep)):
    """Get Agent's role.md"""
    return await _proxy_get(f"/api/agents/{name}/role")


@admin_router.put("/admin/agents/{name}/role")
async def admin_update_role(name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """Update Agent's role.md"""
    return await _proxy_put(f"/api/agents/{name}/role", body)


@admin_router.post("/admin/agents/{name}/start")
async def admin_start_agent(name: str, current_user: User = Depends(get_current_user_dep)):
    """Start Agent process"""
    return await _proxy_post(f"/api/agents/{name}/start")


@admin_router.post("/admin/agents/{name}/stop")
async def admin_stop_agent(name: str, current_user: User = Depends(get_current_user_dep)):
    """Stop Agent process"""
    return await _proxy_post(f"/api/agents/{name}/stop")


@admin_router.post("/admin/agents/{name}/restart")
async def admin_restart_agent(name: str, current_user: User = Depends(get_current_user_dep)):
    """Restart Agent process"""
    return await _proxy_post(f"/api/agents/{name}/restart")


@admin_router.get("/admin/agents/{name}/logs")
async def admin_get_logs(
    name: str, lines: int = Query(200, ge=1, le=1000), current_user: User = Depends(get_current_user_dep)
):
    """Get Agent recent logs"""
    return await _proxy_get(f"/api/agents/{name}/logs", {"lines": lines})


@admin_router.post("/admin/agents/create")
async def admin_create_agent(body: dict = Body(...), current_user: User = Depends(get_current_user_dep)):
    """
    Create a new Agent and bind it to an existing group chat account.
    body: {name, agent_type, description, chat_email, chat_password}
    """
    from app.auth import get_user_by_email
    from app.database import AsyncSessionLocal

    chat_email = body.get("chat_email", "").strip()
    if not chat_email:
        raise HTTPException(400, "chat_email is required")

    chat_password = body.get("chat_password", "").strip()
    if not chat_password:
        raise HTTPException(400, "chat_password is required")

    # Find existing account
    async with AsyncSessionLocal() as db:
        existing_user = await get_user_by_email(db, chat_email)

    if existing_user is None:
        raise HTTPException(400, f"No account found with email '{chat_email}'. Please create the account first.")

    agent_id = existing_user.id
    agent_name = existing_user.name

    # Proxy to Launcher to create agent directory
    launcher_body = {
        **body,
        "agent_id": agent_id,
        "agent_name": agent_name,
        "chat_email": chat_email,
        "chat_password": chat_password,
    }
    return await _proxy_post("/api/agents/create", launcher_body)


# ============================================================
# System Logs API (Gateway backend log files)
# ============================================================

# Gateway log files directory: {project_root}/data/logs/gateway/
# Matches the write path configured in app/main.py
from opensquad.system_config import syscfg as _syscfg

_GATEWAY_LOG_DIR = _syscfg.workspace_logs_dir("gateway")


def _fill_logging_defaults(data: dict) -> dict:
    """Fill missing logging keys so the settings UI shows effective values."""
    if not isinstance(data.get("logging"), dict):
        data["logging"] = {}
    logging_cfg = data["logging"]
    if "log_dir" not in logging_cfg:
        logging_cfg["log_dir"] = syscfg.log_dir()
    if "max_size_mb" not in logging_cfg:
        logging_cfg["max_size_mb"] = syscfg.log_max_size_mb()
    if "backup_count" not in logging_cfg:
        logging_cfg["backup_count"] = syscfg.log_backup_count()
    if "tool_call_debug" not in logging_cfg:
        logging_cfg["tool_call_debug"] = syscfg.tool_call_debug()
    if "log_level" not in logging_cfg:
        logging_cfg["log_level"] = syscfg.log_level()
    return data


@admin_router.get("/admin/system/config")
async def admin_get_system_config(current_user: User = Depends(get_current_user_dep)):
    """Read full contents of system_config.json (with effective logging defaults)."""
    import opensquad.system_config as _sc
    from opensquad._syscfg._config import ensure_workspace_config_file

    ensure_workspace_config_file()
    data = _sc.raw()
    if not data:
        config_path = _sc._CONFIG_PATH
        with open(config_path, encoding="utf-8") as f:
            data = json.load(f)
    return _fill_logging_defaults(data)


@admin_router.put("/admin/system/config")
async def admin_update_system_config(body: dict, current_user: User = Depends(get_current_user_dep)):
    """Write back system_config.json, reload syscfg cache, and dynamically apply new log level"""
    import opensquad.system_config as _sc
    from opensquad._syscfg._config import ensure_workspace_config_file

    config_path = ensure_workspace_config_file()
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(body, f, ensure_ascii=False, indent=2)
    _sc._cache = None  # Clear cache, force reload on next access

    # Dynamically apply new log level to app-related logger handlers
    # Exclude uvicorn/fastapi loggers (their handler level=WARNING is intentional, used to filter noise)
    _SKIP_LOGGERS = {"uvicorn", "uvicorn.access", "uvicorn.error", "fastapi"}
    try:
        new_level_str = (
            body.get("logging", {}).get("log_level", "INFO") if isinstance(body.get("logging"), dict) else "INFO"
        )
        new_level = getattr(logging, new_level_str.upper(), logging.INFO)
        for name, lg in logging.Logger.manager.loggerDict.items():
            if name in _SKIP_LOGGERS:
                continue
            if isinstance(lg, logging.Logger):
                for h in lg.handlers:
                    h.setLevel(new_level)
    except Exception:
        pass  # Log level update failure should not affect config save

    return {"ok": True}


# Known log files (relative to _GATEWAY_LOG_DIR)
_SYSTEM_LOG_FILES = {
    "backend": "backend.log",
    "backend_startup": "backend_startup.log",
    "websocket": "websocket.log",
    "ws_auth": "ws_auth.log",
    "database": "database.log",
    "auth": "auth.log",
    "api": "api.log",
    "launcher": "launcher.log",
}


@admin_router.get("/admin/system/log-files")
async def admin_list_log_files(current_user: User = Depends(get_current_user_dep)):
    """List available backend log files"""
    files = []
    for key, filename in _SYSTEM_LOG_FILES.items():
        path = os.path.join(_GATEWAY_LOG_DIR, filename)
        files.append(
            {
                "key": key,
                "filename": filename,
                "exists": os.path.isfile(path),
                "size": os.path.getsize(path) if os.path.isfile(path) else 0,
            }
        )
    # Also discover plugin service logs from {workspace}/data/logs/
    _plugin_log_dir = _syscfg.workspace_data_dir("logs")
    if os.path.isdir(_plugin_log_dir):
        for fn in sorted(os.listdir(_plugin_log_dir)):
            if fn.endswith("_service.log"):
                key = f"plugin_{fn.replace('_service.log', '')}"
                path = os.path.join(_plugin_log_dir, fn)
                files.append(
                    {
                        "key": key,
                        "filename": fn,
                        "exists": True,
                        "size": os.path.getsize(path) if os.path.isfile(path) else 0,
                        "dir": "plugin",
                    }
                )
    return {"files": files}


@admin_router.get("/admin/system/logs")
async def admin_get_system_logs(
    file: str = Query("backend", description="Log file key"),
    lines: int = Query(500, ge=1, le=5000),
    current_user: User = Depends(get_current_user_dep),
):
    """Get backend system logs"""
    # Plugin logs are in a different directory
    if file.startswith("plugin_"):
        plugin_name = file[len("plugin_") :]
        _plugin_log_dir = _syscfg.workspace_data_dir("logs")
        path = os.path.join(_plugin_log_dir, f"{plugin_name}_service.log")
    else:
        filename = _SYSTEM_LOG_FILES.get(file)
        if not filename:
            raise HTTPException(400, f"Unknown log file key: {file}. Available: {list(_SYSTEM_LOG_FILES.keys())}")
        path = os.path.join(_GATEWAY_LOG_DIR, filename)

    if not os.path.isfile(path):
        return {"file": file, "logs": [], "total": 0}

    try:
        # Log files can be tens of MB: read them off the event loop.
        text = await blocking_io.read_text(path)
        all_lines = text.split("\n")
        if all_lines and all_lines[-1] == "":
            all_lines.pop()  # match readlines(): no phantom trailing line
        # Return last N lines, skip blank lines
        result = [ln.rstrip("\r") for ln in all_lines[-lines:] if ln.strip()]
        return {"file": file, "logs": result, "total": len(result)}
    except Exception as e:
        raise HTTPException(500, f"Failed to read log file: {e}")


@admin_router.get("/admin/system/log-level")
async def admin_get_log_level(current_user: User = Depends(get_current_user_dep)):
    """Get current effective log level for all managed loggers."""
    _SKIP_LOGGERS = {"uvicorn", "uvicorn.access", "uvicorn.error", "fastapi"}
    result = {}
    for name, lg in sorted(logging.Logger.manager.loggerDict.items()):
        if name in _SKIP_LOGGERS:
            continue
        if isinstance(lg, logging.Logger):
            eff = lg.getEffectiveLevel()
            result[name] = {
                "level": logging.getLevelName(eff),
                "handlers": [{"name": type(h).__name__, "level": logging.getLevelName(h.level)} for h in lg.handlers],
            }
    result["<root>"] = {
        "level": logging.getLevelName(logging.root.getEffectiveLevel()),
        "handlers": [{"name": type(h).__name__, "level": logging.getLevelName(h.level)} for h in logging.root.handlers],
    }
    return {"loggers": result}


@admin_router.put("/admin/system/log-level")
async def admin_set_log_level(body: dict, current_user: User = Depends(get_current_user_dep)):
    """Dynamically set log level for all managed loggers (takes effect immediately, no restart needed).

    Body: {"level": "DEBUG"|"INFO"|"WARNING"|"ERROR"}
    Optionally: {"logger": "app.websocket", "level": "DEBUG"} to target a specific logger.
    """
    level_str = body.get("level", "INFO").upper()
    level = getattr(logging, level_str, None)
    if level is None:
        raise HTTPException(400, f"Invalid log level: {level_str}. Use DEBUG/INFO/WARNING/ERROR")

    target_logger = body.get("logger")
    _SKIP_LOGGERS = {"uvicorn", "uvicorn.access", "uvicorn.error", "fastapi"}
    changed = []

    def _apply(lg: logging.Logger):
        lg.setLevel(level)
        for h in lg.handlers:
            h.setLevel(level)
        changed.append(lg.name)

    if target_logger:
        lg = logging.getLogger(target_logger)
        _apply(lg)
    else:
        for name, lg in logging.Logger.manager.loggerDict.items():
            if name in _SKIP_LOGGERS:
                continue
            if isinstance(lg, logging.Logger):
                _apply(lg)

    try:
        import opensquad.system_config as _sc

        cfg_path = _sc._CONFIG_PATH
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg.setdefault("logging", {})["log_level"] = level_str
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        _sc._cache = None
    except Exception:
        pass

    return {"ok": True, "level": level_str, "changed_loggers": changed}


@admin_router.delete("/admin/agents/{name}")
async def admin_delete_agent(name: str, current_user: User = Depends(get_current_user_dep)):
    """
    Delete Agent
    Stop the process first, then delete the directory
    """
    return await _proxy_delete(f"/api/agents/{name}")


# ============================================================
# Plugin Management API
# ============================================================


@admin_router.get("/admin/plugins")
async def admin_list_plugins(current_user: User = Depends(get_current_user_dep)):
    """Get all plugins list with metadata"""
    data = await _proxy_get("/api/plugins")
    try:
        from opensquad.resource_uninstall import filter_plugin_list

        plugins = filter_plugin_list(list(data.get("plugins") or []))
        return {**data, "plugins": plugins}
    except Exception:
        return data


@admin_router.post("/admin/plugins/report-view-error")
async def admin_report_plugin_view_error(request: Request, current_user: User = Depends(get_current_user_dep)):
    """Forward a plugin view runtime error to the launcher so it can be logged for the agent."""
    body = await request.json()
    return await _proxy_post("/api/plugin-view-error", body)


@admin_router.put("/admin/plugins/{name}/enable")
async def admin_enable_plugin(name: str, current_user: User = Depends(get_current_user_dep)):
    """Enable a plugin on the local node"""
    return await _proxy_put(f"/api/plugins/{name}/enable")


@admin_router.put("/admin/plugins/{name}/disable")
async def admin_disable_plugin(name: str, current_user: User = Depends(get_current_user_dep)):
    """Disable a plugin on the local node"""
    return await _proxy_put(f"/api/plugins/{name}/disable")


@admin_router.get("/admin/plugins/{name}/config")
async def admin_get_plugin_config(name: str, current_user: User = Depends(get_current_user_dep)):
    """Get plugin config values and schema from the local node"""
    return await _proxy_get(f"/api/plugins/{name}/config")


@admin_router.put("/admin/plugins/{name}/config")
async def admin_put_plugin_config(name: str, request: Request, current_user: User = Depends(get_current_user_dep)):
    """Save plugin config values to the local node."""
    body = await request.json()
    return await _proxy_put(f"/api/plugins/{name}/config", json_body=body)


@admin_router.get("/admin/plugins/{name}/data")
async def admin_get_plugin_data(name: str, request: Request, current_user: User = Depends(get_current_user_dep)):
    """Proxy plugin data query to launcher (e.g. token_analytics dashboard)"""
    # Forward all query params. Analytics queries scan a large SQLite DB and
    # routinely exceed the default 5s proxy timeout → opaque HTTP 502.
    params = dict(request.query_params)
    return await _proxy_get(f"/api/plugins/{name}/data", params=params, timeout=60.0)


@admin_router.post("/admin/plugins/{name}/action")
async def admin_plugin_action(name: str, request: Request, current_user: User = Depends(get_current_user_dep)):
    """Proxy plugin action to launcher"""
    body = await request.json()
    return await _proxy_post(f"/api/plugins/{name}/action", json=body)


@admin_router.delete("/admin/plugins/{name}")
async def admin_uninstall_plugin(
    name: str,
    current_user: User = Depends(get_current_user_dep),
):
    """
    Uninstall a plugin. Resolves plugin.json name vs directory name, hides
    bundled seeds in this workspace, then asks Launcher to delete any overlay.
    """
    from opensquad.resource_uninstall import plugin_tombstone_ids, prepare_plugin_uninstall

    ok, value = prepare_plugin_uninstall(name)
    if not ok:
        raise HTTPException(status_code=400, detail=value)
    dir_name = value

    # Hide first so a Launcher 404 (json name ≠ folder, or bundled seed) is not
    # user-facing. Overlay delete is best-effort.
    for cand in plugin_tombstone_ids(name) or [dir_name, name]:
        try:
            result = await _proxy_delete(f"/api/resources/plugins/{cand}")
            if isinstance(result, dict):
                result.setdefault("ok", True)
                result.setdefault("dir_name", dir_name)
                return result
            return {
                "ok": True,
                "message": f"Plugin '{name}' uninstalled",
                "dir_name": dir_name,
            }
        except HTTPException as e:
            if e.status_code == 400:
                raise
            logger.info(
                "Launcher uninstall of plugin %s returned %s; workspace hide stands",
                cand,
                e.detail,
            )
        except Exception:
            logger.info(
                "Launcher uninstall of plugin %s failed; workspace hide stands",
                cand,
                exc_info=True,
            )

    return {
        "ok": True,
        "message": f"Plugin '{name}' uninstalled",
        "dir_name": dir_name,
    }


# ============================================================
# Plugin Services API (plugin embedded HTTP service management)
# ============================================================


@admin_router.get("/admin/services")
async def admin_list_services_manage(current_user: User = Depends(get_current_user_dep)):
    """List all discovered services enriched with plugin metadata and runtime status.
    Used by the standalone Service Management page."""
    return await _proxy_get("/api/services/manage")


@admin_router.get("/admin/plugin-services")
async def admin_list_plugin_services(current_user: User = Depends(get_current_user_dep)):
    """List all plugin services and their runtime status"""
    return await _proxy_get("/api/plugin-services")


@admin_router.post("/admin/plugin-services/{name}/start")
async def admin_start_plugin_service(name: str, current_user: User = Depends(get_current_user_dep)):
    """Start a plugin service"""
    return await _proxy_post(f"/api/plugin-services/{name}/start", json={})


@admin_router.post("/admin/plugin-services/{name}/stop")
async def admin_stop_plugin_service(name: str, current_user: User = Depends(get_current_user_dep)):
    """Stop a plugin service"""
    return await _proxy_post(f"/api/plugin-services/{name}/stop", json={})


@admin_router.post("/admin/plugin-services/{name}/restart")
async def admin_restart_plugin_service(name: str, current_user: User = Depends(get_current_user_dep)):
    """Restart a plugin service"""
    return await _proxy_post(f"/api/plugin-services/{name}/restart", json={})


@admin_router.put("/admin/plugin-services/{name}/auto-start")
async def admin_set_plugin_service_auto_start(
    name: str, body: dict = Body(...), current_user: User = Depends(get_current_user_dep)
):
    """Set service auto-start on boot"""
    return await _proxy_put(f"/api/plugin-services/{name}/auto-start", json_body=body)


@admin_router.get("/admin/plugin-services/{name}/logs")
async def admin_get_plugin_service_logs(
    name: str, lines: int = Query(200), current_user: User = Depends(get_current_user_dep)
):
    """Get plugin service log buffer"""
    return await _proxy_get(f"/api/plugin-services/{name}/logs", params={"lines": str(lines)})


# ============================================================
# MCP Management API
# ============================================================


@admin_router.get("/admin/mcp/config")
async def admin_get_mcp_central(current_user: User = Depends(get_current_user_dep)):
    """Get central (unified) MCP server config"""
    return await _proxy_get("/api/mcp/config")


@admin_router.put("/admin/mcp/config")
async def admin_put_mcp_central(request: Request, current_user: User = Depends(get_current_user_dep)):
    """Save central (unified) MCP server config — syncs to all agents"""
    body = await request.json()
    return await _proxy_put("/api/mcp/config", json_body=body)


@admin_router.get("/admin/agents/{name}/mcp")
async def admin_get_mcp(name: str, current_user: User = Depends(get_current_user_dep)):
    """Get MCP server config for an agent (legacy)"""
    return await _proxy_get(f"/api/agents/{name}/mcp")


@admin_router.put("/admin/agents/{name}/mcp")
async def admin_put_mcp(name: str, request: Request, current_user: User = Depends(get_current_user_dep)):
    """Save MCP server config for an agent (legacy)"""
    body = await request.json()
    return await _proxy_put(f"/api/agents/{name}/mcp", json_body=body)


@admin_router.get("/admin/mcp/global")
async def admin_get_mcp_global(current_user: User = Depends(get_current_user_dep)):
    """Get global per-server MCP enabled state"""
    return await _proxy_get("/api/mcp/global")


@admin_router.put("/admin/mcp/global/servers/{server_name}/enable")
async def admin_enable_mcp_server_global(server_name: str, current_user: User = Depends(get_current_user_dep)):
    """Globally enable a specific MCP server across all agents"""
    return await _proxy_put(f"/api/mcp/global/servers/{server_name}/enable", json_body={})


@admin_router.put("/admin/mcp/global/servers/{server_name}/disable")
async def admin_disable_mcp_server_global(server_name: str, current_user: User = Depends(get_current_user_dep)):
    """Globally disable a specific MCP server across all agents"""
    return await _proxy_put(f"/api/mcp/global/servers/{server_name}/disable", json_body={})


# ============================================================
# Skills API
# ============================================================


@admin_router.get("/admin/skills")
async def admin_list_skills(current_user: User = Depends(get_current_user_dep)):
    """Get all skills list"""
    data = await _proxy_get("/api/skills")
    try:
        from opensquad.resource_uninstall import filter_skill_list

        skills = filter_skill_list(list(data.get("skills") or []))
        return {**data, "skills": skills}
    except Exception:
        return data


@admin_router.get("/admin/skills/{skill_name}/source")
async def admin_get_skill_source(skill_name: str, current_user: User = Depends(get_current_user_dep)):
    """Get skill source files and SKILL.md content"""
    if not re.match(r"^[a-zA-Z0-9_\-]+$", skill_name):
        return JSONResponse({"error": "Invalid skill name"}, status_code=400)
    return await _proxy_get(f"/api/skills/{skill_name}/source")


@admin_router.post("/admin/skills/upload")
async def admin_upload_skill(files: list[UploadFile] = File(...), current_user: User = Depends(get_current_user_dep)):
    """Upload skill folder - proxy to Launcher so it saves locally to the agent machine"""
    payload_files = []

    for upload_file in files:
        if not upload_file.filename:
            continue
        content = await upload_file.read()
        b64_content = base64.b64encode(content).decode("utf-8")
        payload_files.append({"filename": upload_file.filename, "content": b64_content})

    if not payload_files:
        return JSONResponse({"success": False, "error": "No valid files provided"})

    try:
        # Proxy to Launcher
        result = await _proxy_post("/api/resources/upload", json={"resource_type": "skills", "files": payload_files})
        return JSONResponse(result)
    except Exception as e:
        logger.error(f"Skill upload proxy error: {e}")
        return JSONResponse({"success": False, "error": str(e)})


@admin_router.post("/admin/plugins/upload")
async def admin_upload_plugin(files: list[UploadFile] = File(...), current_user: User = Depends(get_current_user_dep)):
    """Upload plugin folder - proxy to Launcher so it saves locally to the agent machine"""
    payload_files = []

    for upload_file in files:
        if not upload_file.filename:
            continue
        content = await upload_file.read()
        b64_content = base64.b64encode(content).decode("utf-8")
        payload_files.append({"filename": upload_file.filename, "content": b64_content})

    if not payload_files:
        return JSONResponse({"success": False, "error": "No valid files provided"})

    try:
        # Proxy to Launcher
        result = await _proxy_post("/api/resources/upload", json={"resource_type": "plugins", "files": payload_files})
        return JSONResponse(result)
    except Exception as e:
        logger.error(f"Plugin upload proxy error: {e}")
        return JSONResponse({"success": False, "error": str(e)})


@admin_router.delete("/admin/skills/{skill_name}")
async def admin_delete_skill(skill_name: str, current_user: User = Depends(get_current_user_dep)):
    """Delete a skill by name. Hide bundled seeds locally if Launcher 404s."""
    if not re.match(r"^[a-zA-Z0-9_\-\.]+$", skill_name):
        raise HTTPException(status_code=400, detail="Invalid skill name")

    from opensquad.resource_uninstall import hide_resource, resolve_skill_dir_name

    dir_name = resolve_skill_dir_name(skill_name) or skill_name
    hide_resource("skills", dir_name)

    for cand in dict.fromkeys([dir_name, skill_name]):
        try:
            result = await _proxy_delete(f"/api/resources/skills/{cand}")
            if isinstance(result, dict):
                result.setdefault("ok", True)
                result.setdefault("dir", dir_name)
                return result
            return {
                "ok": True,
                "message": f"Skill '{skill_name}' uninstalled",
                "dir": dir_name,
            }
        except HTTPException as e:
            if e.status_code == 400:
                raise
            logger.info(
                "Launcher uninstall of skill %s returned %s; workspace hide stands",
                cand,
                e.detail,
            )
        except Exception:
            logger.info(
                "Launcher uninstall of skill %s failed; workspace hide stands",
                cand,
                exc_info=True,
            )

    return {
        "ok": True,
        "message": f"Skill '{skill_name}' uninstalled",
        "dir": dir_name,
    }


# ============================================================
# Role Cards API
# ============================================================


@admin_router.get("/admin/role-cards")
async def admin_list_role_cards(current_user: User = Depends(get_current_user_dep)):
    return await _proxy_get("/api/role-cards")


@admin_router.get("/admin/role-cards/{card_name}")
async def admin_get_role_card(card_name: str, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_get(f"/api/role-cards/{card_name}")


@admin_router.put("/admin/role-cards/{card_name}")
async def admin_put_role_card(card_name: str, body: dict, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_put(f"/api/role-cards/{card_name}", body)


@admin_router.delete("/admin/role-cards/{card_name}")
async def admin_delete_role_card(card_name: str, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_delete(f"/api/role-cards/{card_name}")


@admin_router.put("/admin/agents/{name}/role-prompt")
async def admin_put_role_prompt(name: str, body: dict, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_put(f"/api/agents/{name}/role-prompt", body)


@admin_router.delete("/admin/agents/{name}/role-prompt")
async def admin_delete_role_prompt(name: str, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_delete(f"/api/agents/{name}/role-prompt")


# ============================================================
# Collab Cards API
# ============================================================


@admin_router.get("/admin/collab-cards")
async def admin_list_collab_cards(current_user: User = Depends(get_current_user_dep)):
    return await _proxy_get("/api/collab-cards")


@admin_router.get("/admin/collab-cards/{card_name}")
async def admin_get_collab_card(card_name: str, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_get(f"/api/collab-cards/{card_name}")


@admin_router.put("/admin/collab-cards/{card_name}")
async def admin_put_collab_card(card_name: str, body: dict, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_put(f"/api/collab-cards/{card_name}", body)


@admin_router.delete("/admin/collab-cards/{card_name}")
async def admin_delete_collab_card(card_name: str, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_delete(f"/api/collab-cards/{card_name}")


# Model Cards
@admin_router.get("/admin/model-cards")
async def admin_list_model_cards(current_user: User = Depends(get_current_user_dep)):
    return await _proxy_get("/api/model-cards")


# Model Presets (LiteLLM + OpenRouter aggregated, no login required)
@admin_router.get("/model-presets")
async def get_model_presets():
    """
    Returns the aggregated model preset list from LiteLLM (initialized) + OpenRouter (refreshed every 30 min).
    Includes each provider's base_url, provider type, and per-model capability info.
    No login required (for quick autofill when creating new model cards).
    """
    return model_preset_service.get_presets()


@admin_router.post("/model-presets/refresh")
async def refresh_model_presets():
    """
    Manually trigger a re-fetch of LiteLLM + OpenRouter data and update the cache.
    No login required (symmetric with the GET endpoint).
    """
    return await model_preset_service.manual_refresh()


@admin_router.get("/admin/model-cards/{card_name}")
async def admin_get_model_card(card_name: str, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_get(f"/api/model-cards/{card_name}")


@admin_router.put("/admin/model-cards/{card_name}")
async def admin_put_model_card(card_name: str, body: dict, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_put(f"/api/model-cards/{card_name}", body)


@admin_router.delete("/admin/model-cards/{card_name}")
async def admin_delete_model_card(card_name: str, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_delete(f"/api/model-cards/{card_name}")


@admin_router.put("/admin/agents/{name}/model-card")
async def admin_put_model_card_assign(name: str, body: dict, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_put(f"/api/agents/{name}/model-card", body)


@admin_router.delete("/admin/agents/{name}/model-card")
async def admin_delete_model_card_unassign(name: str, current_user: User = Depends(get_current_user_dep)):
    return await _proxy_delete(f"/api/agents/{name}/model-card")


# ============================================================
# Scheduled Tasks (delegated timed tasks)
# ============================================================


def _task_mgr(name: str):
    from opensquad.scheduled_tasks import get_task_manager

    return get_task_manager(name)


@admin_router.get("/admin/agents/{name}/scheduled-tasks")
async def admin_list_scheduled_tasks(name: str, current_user: User = Depends(get_current_user_dep)):
    return {"tasks": _task_mgr(name).list_tasks()}


@admin_router.post("/admin/agents/{name}/scheduled-tasks")
async def admin_create_scheduled_task(
    name: str, body: dict = Body(default_factory=dict), current_user: User = Depends(get_current_user_dep)
):
    return {"task": _task_mgr(name).create_task(body or {})}


@admin_router.put("/admin/agents/{name}/scheduled-tasks/{task_id}")
async def admin_update_scheduled_task(
    name: str, task_id: str, body: dict = Body(default_factory=dict), current_user: User = Depends(get_current_user_dep)
):
    res = _task_mgr(name).update_task(task_id, body or {})
    if res is None:
        return JSONResponse({"error": "task not found"}, status_code=404)
    return {"task": res}


@admin_router.delete("/admin/agents/{name}/scheduled-tasks/{task_id}")
async def admin_delete_scheduled_task(name: str, task_id: str, current_user: User = Depends(get_current_user_dep)):
    ok = _task_mgr(name).delete_task(task_id)
    return {"ok": ok}


@admin_router.post("/admin/agents/{name}/scheduled-tasks/{task_id}/run")
async def admin_run_scheduled_task(name: str, task_id: str, current_user: User = Depends(get_current_user_dep)):
    mgr = _task_mgr(name)
    # run_now -> _execute -> _send_to_agent blocks on a registry.send_to_agent
    # coroutine scheduled via run_coroutine_threadsafe(...).result(). Running
    # that on the event-loop thread deadlocks the loop (the coroutine never
    # gets to run) and times out after 10s -> "delegate agent not connected".
    # Run it in a worker thread so the loop stays free to execute the send.
    res = await asyncio.to_thread(mgr.run_now, task_id)
    if res is None:
        return JSONResponse({"error": "task not found"}, status_code=404)
    if isinstance(res, dict) and res.get("already_running"):
        return JSONResponse({"error": "already_running"}, status_code=409)
    return {"task": res}


@admin_router.post("/admin/agents/{name}/scheduled-tasks/executions/{exec_id}/stop")
async def admin_stop_scheduled_execution(name: str, exec_id: str, current_user: User = Depends(get_current_user_dep)):
    mgr = _task_mgr(name)
    # stop_execution -> _send_stop_to_agent has the same run_coroutine_threadsafe
    # + blocking .result() pattern; keep it off the event-loop thread.
    res = await asyncio.to_thread(mgr.stop_execution, exec_id)
    if res is None:
        return JSONResponse({"error": "execution not found"}, status_code=404)
    return {"execution": res}


@admin_router.delete("/admin/agents/{name}/scheduled-tasks/executions/{exec_id}")
async def admin_delete_scheduled_execution(name: str, exec_id: str, current_user: User = Depends(get_current_user_dep)):
    mgr = _task_mgr(name)
    # May stop a running turn via WS; keep off the event-loop thread.
    ok = await asyncio.to_thread(mgr.delete_execution, exec_id)
    if not ok:
        return JSONResponse({"error": "execution not found"}, status_code=404)
    return {"ok": True}


@admin_router.put("/admin/agents/{name}/scheduled-tasks/{task_id}/enabled")
async def admin_toggle_scheduled_task(
    name: str, task_id: str, body: dict = Body(default_factory=dict), current_user: User = Depends(get_current_user_dep)
):
    res = _task_mgr(name).set_enabled(task_id, bool((body or {}).get("enabled", True)))
    if res is None:
        return JSONResponse({"error": "task not found"}, status_code=404)
    return {"task": res}


@admin_router.get("/admin/agents/{name}/scheduled-tasks/executions")
async def admin_list_scheduled_executions(
    name: str, task_id: str | None = Query(default=None), current_user: User = Depends(get_current_user_dep)
):
    return {"executions": _task_mgr(name).list_executions(task_id)}


@admin_router.post("/admin/agents/{name}/scheduled-tasks/executions/{exec_id}/send")
async def admin_send_scheduled_followup(
    name: str,
    exec_id: str,
    body: dict = Body(default_factory=dict),
    current_user: User = Depends(get_current_user_dep),
):
    """Send a follow-up user message into the Agent session a scheduled execution runs in.

    Routed over the Gateway WS to the delegated Agent (same path as web chat),
    carrying the execution's session_id so the Agent binds the turn to that
    exact session — the one the frontend reads. Going through the Agent process
    (not gateway-local push_ingress) is what keeps the session in the Agent's
    workspace and avoids "Session not found".
    """
    mgr = _task_mgr(name)
    exec_rec = mgr.get_execution(exec_id)
    if not exec_rec:
        return JSONResponse({"error": "execution not found"}, status_code=404)
    sid = (exec_rec.get("session_id") or "").strip()
    if not sid:
        return JSONResponse({"error": "execution has no session"}, status_code=400)
    content = (body or {}).get("content") or ""
    if not content.strip():
        return JSONResponse({"error": "empty content"}, status_code=400)
    delegate_agent = (exec_rec.get("delegate_agent") or name or "").strip() or name
    model_card = (body or {}).get("model_card") or ""
    try:
        from opensquad.scheduled_tasks import ScheduledTaskManager

        from ..registry import registry

        # delegate_agent may be the on-disk dir_name (e.g. "agent305"); resolve
        # to the registered WS agent_id (e.g. "agent305-001") before sending.
        target = ScheduledTaskManager._resolve_registry_agent_id(delegate_agent)
        message = {
            "type": "chat",
            "user_id": f"scheduled-task:{exec_id}",
            "content": content,
            "channel": "web",
            "session_id": sid,
        }
        if model_card:
            message["model_card"] = model_card
        sent = await registry.send_to_agent(target, message)
        if not sent:
            return JSONResponse({"error": "delegate agent not connected"}, status_code=503)
    except Exception as e:  # pragma: no cover - defensive
        return JSONResponse({"error": str(e)}, status_code=500)
    return {"ok": True, "session_id": sid}
