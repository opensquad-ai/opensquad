"""
FastAPI main application entry point
"""

import asyncio
import contextlib
import hmac
import json
import logging
import logging.config
import os
import sys
import threading
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.staticfiles import PathLike
from starlette.types import Scope

# ── Phase 2.5: Workspace initialization (must happen before all other imports) ──
# Ensure workspace is initialized, otherwise all paths will be wrong

# ── PyInstaller compatibility: use executable directory as root in frozen env ──────────────────────
_IS_FROZEN = getattr(sys, "frozen", False)
if _IS_FROZEN:
    # sys.executable = .../dist/run/run.exe
    # All packaged resources (opensquad package, app/, nexuschat-pro/dist, etc.) are under this directory
    _PKG_GATEWAY_DIR = os.path.dirname(sys.executable)
    if _PKG_GATEWAY_DIR not in sys.path:
        sys.path.insert(0, _PKG_GATEWAY_DIR)

from opensquad.system_config import syscfg as _syscfg
from opensquad.utils import blocking_io
from opensquad.workspace_utils import load_last_workspace

# ── Minimal console logger (before workspace-based file logging is set up) ──
_console_log = logging.getLogger("backend_startup")
_console_log.setLevel(logging.DEBUG)
if not _console_log.handlers:
    # Non-blocking: `opensquad start` (quiet mode) gives this process a piped
    # stderr with no reader, so a plain StreamHandler would block inside
    # logging once the pipe filled — freezing the gateway event loop.
    from opensquad.log_setup import nonblocking_console_handler

    _ch = nonblocking_console_handler()
    _ch.setFormatter(logging.Formatter("%(message)s"))
    _console_log.addHandler(_ch)

# !! Important change: workspace is no longer auto-initialized !!
# On startup, attempt to load the last-used workspace; if none exists, use the install directory
# (user selects/creates workspace via the UI)
#
# Frozen (desktop app): resolve workspace via Electron env vars.
# OPENSQUAD_APP_DATA = fixed Electron userData (app prefs).
# OPENSQUAD_USER_DATA = active workspace path (may differ after user switch).
if _IS_FROZEN and (os.environ.get("OPENSQUAD_APP_DATA") or os.environ.get("OPENSQUAD_USER_DATA")):
    from opensquad.workspace_utils import bootstrap_desktop_workspace

    try:
        _ws_path = bootstrap_desktop_workspace()
        _console_log.info("[Workspace] Desktop workspace ready: %s", _ws_path)
    except Exception as _ws_err:
        _console_log.error("[Workspace] Failed to initialize desktop workspace: %s", _ws_err)
        raise
else:
    last_workspace = load_last_workspace()
    if last_workspace and os.path.exists(last_workspace):
        _syscfg.set_workspace(last_workspace)
        _console_log.info("[Workspace] Loaded from last session: %s", last_workspace)
    else:
        # Use install directory as a temporary workspace until user selects/creates one in the UI
        _install_root = _syscfg.get_builtin_root()
        _syscfg.set_workspace(_install_root)
        _console_log.info("[Workspace] No workspace configured, using install directory: %s", _install_root)
        _console_log.info("[Workspace] Please configure workspace in Web UI: Settings -> Workspace")

from app.ai_web.agent_sessions import set_ws_handler as _set_ws_handler
from app.ai_web.routes import router as ai_web_router
from app.ai_web.websocket import agent_handler, launcher_handler, user_handler
from app.api import router
from app.bot_api import router as bot_router
from app.database import init_db
from app.websocket import handle_websocket

# Wire up WS tunnel so remote session reads go through the Launcher WS tunnel
# instead of plain HTTP (which would be unreachable when Gateway is on cloud).
_set_ws_handler(launcher_handler.rpc, launcher_handler.get_any_node_id)
from app.relay_api import router as relay_router  # Gateway-to-gateway group relay
from app.task_api import router as task_worktree_router  # M1: task worktree API
from app.tasks_api import router as tasks_router  # M2: parallel task scheduler API
from app.workspace_api import router as workspace_router  # Added: workspace management API

# ── Log file setup (via dictConfig) ──────────────────────────────────────
# All runtime logs go to {workspace}/data/logs/gateway/ — kept separate
# from source code so they can be managed / cleaned up independently.
# Rotation settings are read from system_config.json (logging section).
_GATEWAY_LOG_DIR = _syscfg.workspace_logs_dir("gateway")
os.makedirs(_GATEWAY_LOG_DIR, exist_ok=True)

_MAX_BYTES = _syscfg.log_max_size_mb() * 1024 * 1024
_BACKUP_COUNT = _syscfg.log_backup_count()
_LOG_FMT_STR = _syscfg.log_format()
_LOG_DATEFMT = _syscfg.log_date_format()


def _handler_cfg(filename: str, level: str = "DEBUG") -> dict:
    """Build handler dict for logging.config.dictConfig."""
    return {
        "class": "opensquad.safe_rotating_handler.SafeRotatingFileHandler",
        "filename": os.path.join(_GATEWAY_LOG_DIR, filename),
        "maxBytes": _MAX_BYTES,
        "backupCount": _BACKUP_COUNT,
        "encoding": "utf-8",
        "formatter": "default",
        "level": level,
    }


logging.config.dictConfig(
    {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "format": _LOG_FMT_STR,
                "datefmt": _LOG_DATEFMT,
            },
        },
        "handlers": {
            "ws_auth": _handler_cfg("ws_auth.log"),
            "backend": _handler_cfg("backend.log", level="WARNING"),
            "websocket": _handler_cfg("websocket.log"),
            "startup": _handler_cfg("backend_startup.log"),
            "database": _handler_cfg("database.log"),
            "auth": _handler_cfg("auth.log"),
            "api": _handler_cfg("api.log"),
        },
        "loggers": {
            # 1. ws_auth.log — WebSocket authentication events
            "ws_auth": {"handlers": ["ws_auth"], "level": "DEBUG", "propagate": False},
            # 2. backend.log — general application + uvicorn access/error logs (WARNING-level handler)
            "uvicorn.access": {"handlers": ["backend"], "level": "DEBUG", "propagate": False},
            "uvicorn.error": {"handlers": ["backend"], "level": "DEBUG", "propagate": False},
            "uvicorn": {"handlers": ["backend"], "level": "DEBUG", "propagate": False},
            "fastapi": {"handlers": ["backend"], "level": "DEBUG", "propagate": False},
            "app": {"handlers": ["backend"], "level": "DEBUG", "propagate": False},
            # 3. websocket.log — WebSocket-related logs
            "app.websocket": {"handlers": ["websocket"], "level": "DEBUG", "propagate": False},
            "app.ai_web.websocket": {"handlers": ["websocket"], "level": "DEBUG", "propagate": False},
            "websocket": {"handlers": ["websocket"], "level": "DEBUG", "propagate": False},
            # 4. backend_startup.log — startup / init events
            "backend_startup": {"handlers": ["startup"], "level": "DEBUG", "propagate": False},
            # 5. database.log — database session / query logs
            "database": {"handlers": ["database"], "level": "DEBUG", "propagate": False},
            "app.database": {"handlers": ["database"], "level": "DEBUG", "propagate": False},
            # 6. auth.log — authentication events
            "auth": {"handlers": ["auth"], "level": "DEBUG", "propagate": False},
            "app.auth": {"handlers": ["auth"], "level": "DEBUG", "propagate": False},
            # 7. api.log — API request handling
            "app.api": {"handlers": ["api"], "level": "DEBUG", "propagate": False},
            # 8. Suppress noisy 3rd-party loggers
            "httpx": {"level": "WARNING", "propagate": False},
            "httpcore": {"level": "WARNING", "propagate": False},
            "httpx._client": {"level": "WARNING", "propagate": False},
            "httpx._config": {"level": "WARNING", "propagate": False},
        },
    }
)

# Named loggers for use in this module
_ws_log = logging.getLogger("ws_auth")
_startup_log = logging.getLogger("backend_startup")


from opensquad.system_config import syscfg


def load_config():
    """Load from unified configuration"""
    return {
        "frontend": {"port": syscfg.port("frontend"), "host": syscfg.host("frontend")},
        "backend": {
            "host": syscfg.host("gateway"),
            "port": syscfg.port("gateway"),
            "cors": {"allow_origins": syscfg.cors_origins()},
        },
    }


# Load configuration
config = load_config()
cors_config = config.get("backend", {}).get("cors", {})

# Startup readiness flags:
#   ready_lite — DB up; auth + agent admin API usable (CLI fast path)
#   ready      — full init (default data, model presets, …)
_app_ready_lite = False
_app_ready = False

# DB table creation runs in the background so the TCP port + ready_lite become
# available earlier; DB-backed lite endpoints wait on this event.
_db_ready: asyncio.Event | None = None
_db_task: asyncio.Task | None = None

_LITE_HTTP_PREFIXES = (
    "/health",
    "/api/auth",
    "/api/groups",
    "/api/ai-web/admin",
    "/api/ai-web/nodes",
    "/api/ai-web/agents",
    "/api/ai-web/agent-sessions",
    "/api/launcher",
)


def _path_allowed_lite(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _LITE_HTTP_PREFIXES)


class ReadinessMiddleware:
    """
    Returns 503 for all HTTP requests (except /health) until the backend is fully initialized.
    Prevents frontend HTTP 500 errors when login/register requests arrive before DB init completes.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not _app_ready:
            path = scope.get("path", "")
            if _app_ready_lite and _path_allowed_lite(path):
                # ready_lite is set as soon as the background DB init is
                # scheduled; DB-backed lite endpoints wait here so they never
                # touch uninitialized tables.
                if _db_ready is not None and not _db_ready.is_set():
                    try:
                        await asyncio.wait_for(_db_ready.wait(), timeout=15.0)
                    except asyncio.TimeoutError:
                        _startup_log.warning(f"ReadinessMiddleware: DB not ready in 15s, 503 for {path}")
                        await send(
                            {
                                "type": "http.response.start",
                                "status": 503,
                                "headers": [(b"content-type", b"text/plain")],
                            }
                        )
                        await send(
                            {
                                "type": "http.response.body",
                                "body": b"Database not ready yet, please retry in a few seconds",
                            }
                        )
                        return
                await self.app(scope, receive, send)
                return
            # Allow health check to pass even before ready
            if path.startswith("/health"):
                await self.app(scope, receive, send)
                return
            if path != "/health":
                _startup_log.warning(f"ReadinessMiddleware: 503 for {path} (backend not ready)")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 503,
                        "headers": [(b"content-type", b"text/plain")],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"Backend not ready yet, please retry in a few seconds",
                    }
                )
                return
        await self.app(scope, receive, send)


class LazyRoutesMiddleware:
    """
    P1-5: mount the heavy admin/market routers on demand.

    Normally the background startup task mounts them shortly after listen; this
    middleware is the safety net for requests that arrive before then (e.g. an
    admin call racing startup) so they never 404.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path.startswith("/api/ai-web/admin") or path.startswith("/api/ai-web/market"):
                try:
                    from app.ai_web.routes._main import ensure_lazy_routers

                    # self.app is the middleware stack, NOT the FastAPI app —
                    # resolve the real app from the module global (available by
                    # request time).
                    ensure_lazy_routers(globals().get("app"))
                except Exception:
                    pass
        await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifecycle management"""
    global _app_ready_lite, _app_ready, _db_ready, _db_task
    _startup_log.info("Backend starting up...")
    # Say which code this process is running, and say it loudly if the files beside it have moved
    # on: a fix that landed after this process started is not running, and that has been mistaken
    # for "the fix did not work" more than once.
    try:
        from opensquad import build_info

        build_info.log_build(_startup_log, what="gateway")
        _BUILD_SNAPSHOT.clear()
        _BUILD_SNAPSHOT.update(build_info.snapshot())
    except Exception:  # noqa: BLE001 - a stamp must never stop the backend
        _startup_log.debug("[Build] could not report the build", exc_info=True)
    # P2-9: warm the default ThreadPoolExecutor now so the first WS connection
    # does not pay thread-creation latency (~80ms on Windows) on its
    # asyncio.to_thread session-cache calls. Subsequent connects drop from
    # ~85ms to ~5ms.
    try:
        await asyncio.to_thread(lambda: None)
    except Exception:
        pass
    # Capture the gateway event loop for scheduled-task delivery so timer-
    # fired tasks can route prompts to the Agent via the Gateway WS registry
    # even before any admin route lazily created a ScheduledTaskManager.
    try:
        from opensquad.scheduled_tasks import (
            set_gateway_loop,
            start_reconcile_loop,
            warm_all_task_managers,
        )

        _loop = asyncio.get_running_loop()
        set_gateway_loop(_loop)
        # Arm persisted scheduled-task timers immediately (do not wait for the
        # admin UI to open the scheduled-tasks page).
        try:
            n = warm_all_task_managers(_loop)
            _startup_log.info(f"Scheduled-task managers warmed: {n}")
        except Exception as _warm_e:
            _startup_log.warning(f"warm_all_task_managers failed: {_warm_e}")
        # Keep adopting task files written after this point. The Agent's
        # scheduled-task tool runs in a process without an event loop, so it
        # can persist a task but never deliver a fire; warm-up only ran once,
        # so without this tick such a task stayed invisible to the gateway and
        # failed at its fire time with "delegate agent not connected".
        try:
            start_reconcile_loop(_loop)
        except Exception as _rec_e:
            _startup_log.warning(f"start_reconcile_loop failed: {_rec_e}")
    except Exception as _e:
        _startup_log.warning(f"set_gateway_loop failed: {_e}")
    # Agent WS liveness sweeper: drop half-dead connections where send_text
    # succeeds but the agent message loop never processes chat.
    try:
        from app.ai_web.registry import registry as _agent_registry

        _agent_registry.ensure_liveness_loop(asyncio.get_running_loop())
    except Exception as _e:
        _startup_log.warning(f"agent liveness sweeper start failed: {_e}")
    # Relay outbox retry: pushes a paired machine could not receive are queued on
    # disk, so this resumes them after a restart of this machine (and keeps trying
    # while the peer is off — the message no longer disappears).
    try:
        from app import relay as _relay

        _relay.ensure_retry_loop(asyncio.get_running_loop())
    except Exception as _e:
        _startup_log.warning(f"relay outbox retry start failed: {_e}")
    # Initialize database in the background — the TCP port and ready-lite
    # become available immediately; DB-backed lite endpoints wait on
    # _db_ready in ReadinessMiddleware.
    _db_ready = asyncio.Event()

    async def _init_db_background() -> None:
        try:
            await init_db()
            _startup_log.info("Database initialized")
        except Exception as _db_e:
            _startup_log.error(f"Database init failed: {_db_e}")
        finally:
            if _db_ready is not None:
                _db_ready.set()

    _db_task = asyncio.create_task(_init_db_background())

    # Phase 1 (fast): CLI / auth / agent admin can proceed
    _app_ready_lite = True
    _startup_log.info("Backend ready-lite (auth + agent admin)")

    async def _task_init_data():
        try:
            from init_data import init_default_data

            await init_default_data()
            _startup_log.info("Backend ready: default data initialized")
        except Exception as _e:
            _startup_log.warning(f"Default data init skipped: {_e}")

    async def _task_reset_users():
        try:
            from sqlalchemy import update

            from app.database import AsyncSessionLocal
            from app.models import User, UserStatus

            async with AsyncSessionLocal() as db:
                await db.execute(update(User).where(User.status == UserStatus.ONLINE).values(status=UserStatus.OFFLINE))
                await db.commit()
            _startup_log.info("Reset all online users to offline on startup")
        except Exception as e:
            _startup_log.warning(f"Failed to reset user statuses on startup: {e}")

    async def _task_model_presets():
        try:
            from app.ai_web import model_preset_service

            await model_preset_service.initialize()
            _startup_log.info("Model preset service initialized from disk cache")
        except Exception as e:
            _startup_log.warning(f"Model preset service init failed: {e}")

    async def _task_lazy_routes():
        # P1-5: import the heavy admin/market routers in the background so the
        # gateway starts listening before their ~1.1s import completes.
        try:
            from app.ai_web.routes._main import ensure_lazy_routers

            ensure_lazy_routers(app)
            _startup_log.info("Lazy routes mounted (background)")
        except Exception as e:
            _startup_log.warning(f"Lazy route mount failed: {e}")

    async def _finish_heavy_startup() -> None:
        global _app_ready
        await asyncio.gather(
            _task_init_data(),
            _task_reset_users(),
            _task_model_presets(),
            _task_lazy_routes(),
        )
        _app_ready = True
        _startup_log.info("Backend fully ready")

    _heavy_task = asyncio.create_task(_finish_heavy_startup())

    # ── Config hot-reload watcher ──
    _config_watch_stop = threading.Event()

    def _config_watch_loop():
        """Poll system_config.json for changes and apply hot-reloadable settings."""
        from opensquad.system_config import syscfg as _sc

        _last_mtime = 0.0
        try:
            _watch_path = _sc.workspace_config_path()
        except Exception:
            _watch_path = None
        if _watch_path and os.path.isfile(_watch_path):
            _last_mtime = os.path.getmtime(_watch_path)
        while not _config_watch_stop.is_set():
            _config_watch_stop.wait(15)
            if _config_watch_stop.is_set():
                break
            if not _watch_path or not os.path.isfile(_watch_path):
                continue
            try:
                current_mtime = os.path.getmtime(_watch_path)
                if current_mtime > _last_mtime:
                    _last_mtime = current_mtime
                    # Trigger syscfg reload
                    _sc.reload()
                    # Detect log_level change
                    new_log_level = _syscfg.log_level()
                    root_logger = logging.getLogger()
                    root_logger.setLevel(getattr(logging, new_log_level.upper(), logging.INFO))
                    _startup_log.info(f"[config-watch] Config reloaded: log_level={new_log_level}")
                    # Detect CORS change
                    new_cors = _syscfg.cors_origins()
                    _startup_log.info(f"[config-watch] CORS origins = {new_cors}")
                    # Note: port/host changes require restart
                    _old_ports = (config.get("backend", {}).get("port"), config.get("backend", {}).get("host"))
                    _new_port = _syscfg.port("gateway")
                    _new_host = _syscfg.host("gateway")
                    if _old_ports != (_new_port, _new_host):
                        _startup_log.warning(
                            f"[config-watch] Port/host changed: {_old_ports} -> ({_new_port}, {_new_host}). "
                            "Restart required for these settings to take effect."
                        )
            except Exception as _we:
                _startup_log.warning(f"[config-watch] Watch error: {_we}")

    _config_watch_thread = threading.Thread(target=_config_watch_loop, daemon=True, name="config-watch")
    _config_watch_thread.start()
    _startup_log.info("Config hot-reload watcher started")

    yield

    _heavy_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _heavy_task

    # Cancel the background DB-init task if still running.
    if _db_task is not None and not _db_task.done():
        _db_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _db_task

    # Stop config watcher
    _config_watch_stop.set()
    _config_watch_thread.join(timeout=3)

    # Clean up resources on shutdown
    _startup_log.info("Backend shutting down")
    try:
        from app.ai_web import model_preset_service

        model_preset_service.shutdown()
    except Exception:
        pass
    # Close shared httpx clients (admin launcher proxy + GitHub TLS).
    try:
        from app.ai_web.routes._admin import close_shared_http_client

        await close_shared_http_client()
    except Exception:
        pass


# Create FastAPI application
app = FastAPI(title="OpenSquad API", description="OpenSquad gateway backend API", version="1.0.0", lifespan=lifespan)

# Filled in at startup so /health can answer without walking the source tree on every probe.
_BUILD_SNAPSHOT: dict[str, object] = {}

# Configure CORS - read allowed origins from system_config.json's gateway.cors_origins
# (falls back to security.cors_allow_origins for backward compatibility).
# Defaults to ["http://localhost:5173"] for local development.
# For production, explicitly set gateway.cors_origins in system_config.json.
_allowed_origins = _syscfg.cors_origins()
_allow_creds = _allowed_origins != ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=_allow_creds,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Compress dist JS/CSS for remote browsers (Electron local load is unaffected).
app.add_middleware(GZipMiddleware, minimum_size=1024)
# Restrict credentials=True services (plugin_registry, jsondb, external_api) to localhost only.

# Readiness middleware: returns 503 until DB + default data init completes
app.add_middleware(ReadinessMiddleware)
# P1-5: mounts heavy admin/market routers on first admin request (safety net;
# the background startup task normally mounts them earlier).
app.add_middleware(LazyRoutesMiddleware)


# Register API routes
app.include_router(router, prefix="/api")
app.include_router(bot_router, prefix="/api")
app.include_router(ai_web_router)  # AI Web API routes
app.include_router(workspace_router)  # Workspace management API
app.include_router(task_worktree_router)  # Task worktree (M1) API
app.include_router(tasks_router)  # Parallel task scheduler (M2) API
app.include_router(relay_router, prefix="/api")  # Gateway-to-gateway group relay


# Group chat WebSocket endpoint
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """Group chat WebSocket connection endpoint"""
    # Retrieve token from query parameters
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=4001, reason="Missing token")
        return

    await handle_websocket(websocket, token)


# AI Web WebSocket endpoints
@app.websocket("/ai-ws/register")
async def ai_agent_register(websocket: WebSocket):
    """Agent registration endpoint"""
    await agent_handler.handle_agent_register(websocket)


@app.websocket("/ai-ws/launcher")
async def ai_launcher_tunnel(websocket: WebSocket):
    """Launcher admin RPC tunnel — Launcher connects here from home machine."""
    await launcher_handler.handle_launcher_connect(websocket)


@app.websocket("/ai-web/ws/{agent_id}")
async def ai_user_chat(websocket: WebSocket, agent_id: str):
    """User-to-agent chat endpoint"""
    token = websocket.query_params.get("token")

    async def _reject(code: int, reason: str) -> None:
        # Must accept before close — otherwise browsers can stick in CONNECTING
        # (readyState=0) forever and chat appears dead after service restart.
        try:
            await websocket.accept()
        except Exception:
            return
        try:
            await websocket.close(code=code, reason=reason)
        except Exception:
            pass

    if not token:
        _ws_log.warning("[AI Web WS] Missing token for agent %s", agent_id)
        await _reject(4001, "Missing token")
        return

    # Check against configured gateway_token (for adapter connections)
    cfg_gateway_token = syscfg.auth("gateway_token")
    if (
        cfg_gateway_token
        and cfg_gateway_token not in ("", "YOUR_GATEWAY_TOKEN_HERE")
        and hmac.compare_digest(token, cfg_gateway_token)
    ):
        user_id = "adapter-user"
        _ws_log.info("[AI Web] Adapter connected to agent %s", agent_id)
    else:
        # Decode token to get user_id
        from app.auth import decode_token

        _ws_log.debug("[AI Web WS] Decoding token for agent %s, token length=%d", agent_id, len(token))
        payload = decode_token(token)
        if not payload:
            _ws_log.error("[AI Web WS] REJECTED: invalid token for agent %s", agent_id)
            await _reject(4001, "Invalid token")
            return

        user_id = payload.get("sub")
        if not user_id:
            _ws_log.error("[AI Web WS] REJECTED: no 'sub' in token payload for agent %s", agent_id)
            await _reject(4001, "Invalid user")
            return

        _ws_log.debug("[AI Web WS] ACCEPTED: user=%s -> agent=%s", user_id, agent_id)

    await user_handler.handle_user_chat(websocket, agent_id, user_id)


# Health check
@app.get("/health")
async def health_check():
    """Health check endpoint (returns before full init; check ``ready`` for UI load)."""
    build = dict(_BUILD_SNAPSHOT)
    if not build:
        try:
            from opensquad import build_info

            build = {
                "version": build_info.version(),
                "commit": build_info.commit(),
                "source_root": str(build_info.SOURCE_ROOT),
            }
        except Exception:  # noqa: BLE001 - health must answer even without a stamp
            build = {}
    return {
        "status": "ok",
        "service": "OpenSquad API",
        "ready_lite": _app_ready_lite,
        "ready": _app_ready,
        "build": build,
    }


@app.get("/health/ready-lite")
async def health_ready_lite():
    """Fast readiness probe for CLI — DB up; auth + agent admin routes allowed."""
    return {"ready_lite": _app_ready_lite, "ready": _app_ready}


# Launcher management API proxy (production / desktop parity with Vite dev proxy).
# Frontend may call /api/launcher/api/... which Vite rewrites to launcher :9600.
# Without this route, unmatched PUT requests fall through to StaticFiles → 405.
@app.api_route(
    "/api/launcher/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
)
async def launcher_http_proxy(path: str, request: Request):
    """Forward /api/launcher/* to the launcher management server."""
    base = syscfg.launcher_url().rstrip("/")
    target = f"/{path}"
    if request.url.query:
        target += f"?{request.url.query}"

    hop_by_hop = {"host", "content-length", "connection", "transfer-encoding"}
    headers = {k: v for k, v in request.headers.items() if k.lower() not in hop_by_hop}
    body = await request.body()

    from app.http_clients import get_local_http_client

    try:
        client = get_local_http_client()
        upstream = await client.request(request.method, f"{base}{target}", content=body, headers=headers, timeout=30.0)
    except httpx.ConnectError:
        return Response(
            content='{"detail":"Launcher is not running"}',
            status_code=502,
            media_type="application/json",
        )
    except httpx.RequestError as exc:
        # Name the exception type: an httpx timeout stringifies to "", and that empty
        # message is what the UI showed as a bare "Launcher proxy error". json.dumps so a
        # message containing quotes cannot produce invalid JSON.
        return Response(
            content=json.dumps({"detail": f"Launcher proxy error: {type(exc).__name__}: {exc} ({target})"}),
            status_code=502,
            media_type="application/json",
        )

    excluded = {"content-encoding", "transfer-encoding", "connection"}
    out_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in excluded}
    return Response(content=upstream.content, status_code=upstream.status_code, headers=out_headers)


# Static file serving (frontend application)
# Frontend files are bundled with the installation package

# ── PyInstaller-compatible path ──────────────────────────────────────────────
# Normal source layout: app/main.py → backend/ → gateway/ → (nexuschat-pro/dist under gateway/)
# Packaged (PyInstaller 6.x): the spec adds the frontend dist via
#   `datas += [(FRONTEND_DIST, "nexuschat-pro/dist")]`
# and COLLECT places datas under <exe-dir>/_internal/, so the live path is
# <exe-dir>/_internal/nexuschat-pro/dist. We probe both so a 5.x build
# (legacy layout, files at <exe-dir>/...) still works.
if _IS_FROZEN:
    _pkg_gateway = os.path.dirname(sys.executable)
    _frozen_root = os.path.join(_pkg_gateway, "_internal")
else:
    _pkg_gateway = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    _frozen_root = None

_frontend_candidate = os.path.join(_frozen_root, "nexuschat-pro", "dist") if _frozen_root else None
if _frontend_candidate and os.path.isdir(_frontend_candidate):
    FRONTEND_DIST = _frontend_candidate
else:
    FRONTEND_DIST = os.path.normpath(os.path.join(_pkg_gateway, "nexuschat-pro", "dist"))

# ── Phase 2.5: Runtime resources use workspace path ──
# Uploads live at <workspace>/data/uploads in BOTH dev and frozen modes. In the
# desktop app the workspace IS Electron's userData dir (set above), so uploads
# persist per-user alongside chat.db and are served consistently. (Previously
# frozen mode used <userData>/uploads directly, which diverged from the
# workspace layout and left historical dev uploads unreachable.) The directory
# is also created by ensure_workspace_structure(), but we makedirs here too so
# the StaticFiles mount below never points at a missing dir.
UPLOAD_DIR = syscfg.workspace_uploads_dir()
# Plugins code is in the installation directory (read-only resources)
PLUGINS_ROOT = syscfg.builtin_resources_dir("plugins")

os.makedirs(UPLOAD_DIR, exist_ok=True)

# Mount order: exact matches take priority
# Plugin static resources and uploads are mounted first; frontend is mounted last
if os.path.exists(PLUGINS_ROOT):
    app.mount("/api/plugins/static", StaticFiles(directory=PLUGINS_ROOT), name="plugins_static")

app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

# ── Frontend serving ─────────────────────────────────────────────────────────
# In development, the Vite dev server (port 5173) provides HMR hot-reload.
# Instead of forcing the user to visit :5173 separately (or rebuild dist/ after
# every change), we detect whether Vite is running and reverse-proxy all
# non-API requests to it. In production (no Vite), we serve the built dist/.
import socket as _socket

import httpx as _httpx

_VITE_HOST = os.environ.get("VITE_DEV_HOST", "127.0.0.1")
_VITE_PORT = int(os.environ.get("VITE_DEV_PORT", str(_syscfg.port("frontend"))))


def _is_vite_running(host: str = _VITE_HOST, port: int = _VITE_PORT) -> bool:
    """Check if the Vite dev server is listening.

    On some Windows hosts a firewall silently drops localhost traffic to the
    Vite port, causing the socket probe to hang for seconds. Keep the timeout
    very short so import-time detection never stalls gateway startup.
    """
    try:
        with _socket.create_connection((host, port), timeout=0.1):
            return True
    except (OSError, TimeoutError):
        return False


# Desktop / PyInstaller builds must serve bundled dist/, never proxy to Vite.
# A false-positive on the frontend port (e.g. 9530) would proxy to a non-Vite
# listener and leave the Electron window blank.
_disable_vite_proxy = _IS_FROZEN or os.environ.get("OPENSQUAD_DISABLE_VITE_PROXY") == "1"
_VITE_AVAILABLE = (not _disable_vite_proxy) and _is_vite_running()
if _disable_vite_proxy:
    _startup_log.info(
        "[Frontend] Vite proxy disabled (frozen=%s, env=%s) — serving dist/ at %s",
        _IS_FROZEN,
        os.environ.get("OPENSQUAD_DISABLE_VITE_PROXY", ""),
        FRONTEND_DIST,
    )
elif _VITE_AVAILABLE:
    _startup_log.info(
        "[Frontend] Vite dev server detected at %s:%d — enabling reverse proxy "
        "(HMR hot-reload active via single port %d)",
        _VITE_HOST,
        _VITE_PORT,
        syscfg.port("gateway"),
    )


def _serve_dist_file(path: str):
    """Serve a file from the built frontend dist/ directory, if it exists.

    Falls back to index.html for unknown paths, so a deep link still loads the
    app shell. (Plain ``StaticFiles(..., html=True)`` does not do that — its
    index.html fallback only applies to a directory URL, and it otherwise
    serves a ``404.html`` when one exists.) Returns None if the file is not
    found.
    """
    if not os.path.exists(FRONTEND_DIST):
        return None
    safe_path = os.path.normpath(path).lstrip(os.sep)
    file_path = os.path.join(FRONTEND_DIST, safe_path)
    # Prevent directory traversal outside dist/
    if not file_path.startswith(os.path.normpath(FRONTEND_DIST) + os.sep) and file_path != os.path.normpath(
        FRONTEND_DIST
    ):
        file_path = os.path.join(FRONTEND_DIST, "index.html")
    if os.path.isfile(file_path):
        return file_path
    index_path = os.path.join(FRONTEND_DIST, "index.html")
    if os.path.isfile(index_path):
        return index_path
    return None


# ── Cache policy for the built UI ────────────────────────────────────────────
# Starlette's StaticFiles sends only ``etag`` / ``last-modified``. With no
# Cache-Control at all, Chromium falls back to *heuristic* freshness — 10% of
# the time since Last-Modified — which, after a few days of use, is hours
# during which the un-hashed ``index.html`` is served from the on-disk cache
# without ever asking this server. Electron keeps that cache in userData
# (``Cache`` / ``Code Cache`` / ``GPUCache``), so it survives a reinstall *and*
# a restart. A stale shell keeps referencing the previous release's hashed
# chunks — also still cached — so the whole UI reverts to the old release and
# only Ctrl+Shift+R (or deleting those directories) escapes it. That is the
# "still shows the old version after I restart the app" report.
#
# So: the shell revalidates on every launch (a 304 is cheap), and the
# content-addressed bundles under ``assets/`` may be cached forever.
_SHELL_CACHE_CONTROL = "no-cache"
_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
_HASHED_ASSET_DIR = "assets"


def _frontend_cache_control(full_path: PathLike) -> str:
    """Cache policy for one file under the built frontend dist/."""
    parts = str(full_path).replace("\\", "/").split("/")
    if parts[-1].endswith(".html"):
        return _SHELL_CACHE_CONTROL
    if len(parts) >= 2 and parts[-2] == _HASHED_ASSET_DIR:
        return _ASSET_CACHE_CONTROL
    return _SHELL_CACHE_CONTROL


class _FrontendStaticFiles(StaticFiles):
    """StaticFiles for dist/ that always states an explicit cache policy."""

    def file_response(
        self,
        full_path: PathLike,
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = _frontend_cache_control(full_path)
        return response


if _VITE_AVAILABLE:
    # Reverse-proxy mode: forward non-API requests to Vite for HMR.
    # API routes (/api/*, /ai-web/*, /ai-ws/*, /ws, /uploads) are already
    # registered above and take priority over this catch-all.
    from fastapi import Request
    from fastapi.responses import Response

    # trust_env=False prevents httpx from picking up system proxy settings
    # (HTTP_PROXY/HTTPS_PROXY), which can cause ConnectError on Windows when
    # targeting localhost (e.g. 502 / infinite hang).
    # A short overall timeout prevents a dead Vite dev server from blocking
    # gateway requests for too long on hosts with a silent-drop firewall.
    _vite_client = _httpx.AsyncClient(
        base_url=f"http://{_VITE_HOST}:{_VITE_PORT}",
        timeout=_httpx.Timeout(10.0, connect=1.0),
        trust_env=False,
    )

    # A dead Vite server used to be re-probed on EVERY static asset request, and
    # each failure built a brand-new client: `httpx.AsyncClient(...)` calls
    # `ssl.create_default_context()` synchronously, which costs 600-1300ms on
    # this platform (measured 692ms mean; 88ms for the bare SSL context alone).
    # Built once per request *on the event loop*, that is a hard block: the
    # whole gateway stops answering.
    #
    # Measured 2026-10-31: 891 rebuilds while Vite was down. py-spy caught the
    # worker frozen three times in a row inside
    #   create_default_context -> create_ssl_context -> AsyncClient.__init__
    #   -> _vite_proxy (main.py)
    # and the visible symptoms were `/health` timing out after 25s, `/api/groups`
    # answering 401 after 17s, every agent's WebSocket handshake timing out at
    # 10s, keepalive pongs never sent, Launcher's tunnel dropping for 16s, and
    # `im.send_message` failing with "Max retries exceeded" / "Failed to join
    # group ... read timeout=5".
    #
    # The dist/ fallback is what those requests get anyway, so build the client
    # once at import (off the loop) and re-probe at most once per window.
    _VITE_PROBE_COOLDOWN_S = 15.0
    _vite_down_until = 0.0
    #: Header stamped on every request we forward to Vite (see the loop guard).
    _VITE_FORWARD_MARK = "x-opensquad-vite-forward"

    # Vite HMR uses a WebSocket on the same port; we can't easily proxy WS
    # through FastAPI, but Vite's HMR client falls back to its own connection
    # to 5173 automatically. The key win is that the HTML/JS/CSS served by
    # the backend now comes from Vite (with HMR client injected).

    async def _serve_dist_response(path: str) -> Response:
        """Answer from the built dist/ (or a 502 explaining how to rebuild)."""
        dist_file = _serve_dist_file(path)
        if dist_file:
            content_type = "application/octet-stream"
            if dist_file.endswith(".html"):
                content_type = "text/html"
            elif dist_file.endswith(".js"):
                content_type = "application/javascript"
            elif dist_file.endswith(".css"):
                content_type = "text/css"
            # dist assets are MB-scale: read them off the event loop.
            return Response(
                content=await blocking_io.read_bytes(dist_file),
                media_type=content_type,
                headers={"Cache-Control": _frontend_cache_control(dist_file)},
            )
        return Response(
            content="<html><body><h2>Frontend dev server unavailable</h2>"
            "<p>The Vite dev server is not running and no built dist/ "
            "files were found. Start it with <code>npm run dev</code> "
            "in nexuschat-pro/, or build dist/ with "
            "<code>npm run build</code>.</p></body></html>",
            status_code=502,
            media_type="text/html",
        )

    @app.api_route(
        "/{path:path}",
        methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    )
    async def _vite_proxy(path: str, request: Request):
        """Proxy non-API requests to the Vite dev server.

        If Vite becomes unreachable (e.g. it crashed or a Windows firewall is
        silently dropping localhost packets), fall back to serving the built
        dist/ files so the UI keeps working.
        """
        # _vite_client is defined in the enclosing module scope; declare it
        # global so the except block's reassignment below mutates the same
        # object instead of triggering UnboundLocalError on first read.
        global _vite_client, _vite_down_until

        # CRITICAL: this catch-all `/{path:path}` route is registered AFTER
        # the WS/API routes, but FastAPI still routes anything they did not
        # match here — and forwarding those to Vite is not merely wrong, it
        # LOOPS: vite.config.ts proxies /api, /uploads and /ai-web straight back
        # to this same gateway. An unmatched /api/... therefore ping-pongs
        # gateway -> Vite -> gateway until the connection pool empties, and every
        # PoolTimeout takes the failure branch below (which used to rebuild the
        # httpx client and block the loop for ~700ms each time).
        #
        # Measured 2026-10-31: 891 "unreachable" warnings and 25s /health
        # timeouts while Vite was alive the whole time — its supervisor log
        # shows no exit between 15:23:04 and the moment the storm stopped.
        #
        # Reject every prefix this gateway owns (WebSocket handshakes and the
        # API namespaces Vite proxies back to us); everything else is a real
        # SPA route and belongs to Vite.
        if path.startswith(("ai-ws/", "ai-web/", "api/", "uploads/")) or path in (
            "ai-ws",
            "ai-web",
            "ws",
            "api",
            "uploads",
        ):
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail=f"Not Found: /{path}")

        # Loop guard, belt and braces: if this request already carries the mark
        # we add when forwarding, then the "upstream" is us. Answer instead of
        # bouncing it again — covers any prefix the list above does not know.
        if request.headers.get(_VITE_FORWARD_MARK) == "1":
            return Response(
                content="<html><body><h2>Proxy loop detected</h2>"
                "<p>This path is served by the gateway and must not be forwarded "
                "to the dev server.</p></body></html>",
                status_code=502,
                media_type="text/html",
            )

        # Vite is known down: answer from dist/ without paying another connect
        # timeout on every asset. Re-probing once per cooldown window is enough
        # to notice it coming back.
        if time.monotonic() < _vite_down_until:
            return await _serve_dist_response(path)

        # Build the target URL
        url_path = f"/{path}"
        if request.url.query:
            url_path += f"?{request.url.query}"

        # Forward the request to Vite
        try:
            forward_headers = {k: v for k, v in request.headers.items() if k.lower() != "host"}
            # Mark the hop so our own catch-all can refuse to forward it again.
            forward_headers[_VITE_FORWARD_MARK] = "1"
            vite_resp = await _vite_client.request(
                request.method,
                url_path,
                headers=forward_headers,
                content=await request.body(),
            )
            # Strip hop-by-hop headers
            excluded = {"content-encoding", "transfer-encoding", "connection"}
            headers = {k: v for k, v in vite_resp.headers.items() if k.lower() not in excluded}
            return Response(content=vite_resp.content, status_code=vite_resp.status_code, headers=headers)
        except (_httpx.ConnectError, _httpx.ConnectTimeout) as exc:
            # Vite really is gone. Do NOT rebuild the client here — the old one
            # is still usable, and rebuilding it on every failed request is what
            # froze the loop (692ms each, 891 times).
            _vite_down_until = time.monotonic() + _VITE_PROBE_COOLDOWN_S
            _startup_log.warning(
                "Vite dev server at %s:%d unreachable (%s) — serving built dist/ fallback "
                "(not probing again for %.0fs)",
                _VITE_HOST,
                _VITE_PORT,
                exc.__class__.__name__,
                _VITE_PROBE_COOLDOWN_S,
            )
            return await _serve_dist_response(path)
        except (_httpx.TimeoutException, _httpx.NetworkError, TimeoutError) as exc:
            # Vite is listening but did not answer in time — normal right after a
            # restart while it compiles the modules a page load asks for. This is
            # NOT "down": arming the cooldown here would serve the stale dist/
            # build to someone whose dev server is merely busy, so answer 504 and
            # let the browser retry against live Vite.
            _startup_log.warning(
                "Vite dev server at %s:%d did not answer in time (%s) — 504 to the client, "
                "no fallback (it is compiling, not gone)",
                _VITE_HOST,
                _VITE_PORT,
                exc.__class__.__name__,
            )
            return Response(
                content="<html><body><h2>Dev server is still starting</h2>"
                "<p>Vite is running but has not finished compiling this module. "
                "Retry in a moment.</p></body></html>",
                status_code=504,
                media_type="text/html",
            )

elif os.path.exists(FRONTEND_DIST):
    _startup_log.info("[Frontend] Serving static dist from %s", FRONTEND_DIST)
    app.mount("/", _FrontendStaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")
else:
    _startup_log.error("[Frontend] dist directory not found: %s — UI will be blank", FRONTEND_DIST)


if __name__ == "__main__":
    import uvicorn

    from opensquad.system_config import syscfg

    # Read from gateway/config.json, fallback to system_config
    backend_config = config.get("backend", {})
    uvicorn.run(
        "app.main:app",
        host=backend_config.get("host", "0.0.0.0"),
        port=backend_config.get("port", syscfg.port("gateway")),
        reload=backend_config.get("reload", False),
        log_level=backend_config.get("log_level", "warning"),
        access_log=False,
        # Generous server-side WS ping window so long agent turns (blocked
        # briefly by session JSON/disk writes) do not get disconnected as
        # "keepalive ping timeout" → agent flips offline → UI 重连中.
        ws_ping_interval=30,
        ws_ping_timeout=90,
    )
