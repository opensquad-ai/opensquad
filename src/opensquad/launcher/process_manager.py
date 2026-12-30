"""
Process management for OpenSquad Launcher.

Contains AgentProcess, PluginServiceProcess, and process lifecycle utilities.
Extracted from launcher.py to improve maintainability.
"""

import functools
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from typing import IO

from opensquad.proc_text import native_text_kwargs, to_text, utf8_text_kwargs
from opensquad.utils.bundle_env import sanitize_library_path

_log = logging.getLogger("launcher.process_manager")


# Shared package-name → import-name mapping. Loaded once from pkg_import_map.json
# so _install_builtin_plugin_deps() and PluginServiceProcess._install_dependencies()
# use the same source of truth (previously maintained in two separate dicts).
# Add new entries to pkg_import_map.json when a pip distribution name differs
# from its import name (e.g. "beautifulsoup4" → "bs4").
_PKG_IMPORT_MAP_PATH = os.path.join(os.path.dirname(__file__), "pkg_import_map.json")

# Always-on aliases so critical packages work even when pkg_import_map.json is
# stale in a long-lived launcher process (map is otherwise loaded once at import).
_BUILTIN_IMPORT_ALIASES: dict[str, str] = {
    "pyyaml": "yaml",
    "PyYAML": "yaml",
    "openai-whisper": "whisper",
    "flask-cors": "flask_cors",
    "beautifulsoup4": "bs4",
    "opencv-python": "cv2",
    "python-dotenv": "dotenv",
    "scikit-learn": "sklearn",
}


def _load_pkg_import_map() -> dict[str, str]:
    try:
        with open(_PKG_IMPORT_MAP_PATH, encoding="utf-8") as _f:
            data = json.load(_f)
        loaded = {k: v for k, v in data.items() if not k.startswith("_")}
    except Exception as _e:
        _log.warning(f"Failed to load pkg_import_map.json: {_e}; using builtin aliases only.")
        loaded = {}
    return {**_BUILTIN_IMPORT_ALIASES, **loaded}


def _pkg_import_map() -> dict[str, str]:
    """Fresh map each call so launcher does not need restart after map edits."""
    return _load_pkg_import_map()


_PKG_IMPORT_MAP = _load_pkg_import_map()

_PYINSTALLER_PATH_MARKERS = (
    os.path.join("backend-win", "run"),
    os.path.join("backend-mac", "run"),
    os.path.join("backend-linux", "run"),
    "_internal",
)


def _is_pyinstaller_internal_path(path: str) -> bool:
    if not path:
        return False
    norm = os.path.normcase(os.path.normpath(path))
    return any(marker in norm for marker in _PYINSTALLER_PATH_MARKERS)


def _sanitize_path_for_child(path_value: str) -> str:
    parts = [p for p in path_value.split(os.pathsep) if p and not _is_pyinstaller_internal_path(p)]
    return os.pathsep.join(parts)


# ── Plugin interpreter (frozen builds) ─────────────────────────────────
# Non-Windows bundles ship no Agent Python: the desktop package only contains
# the backend binary, and the setup wizard's embeddable runtime is Windows-only.
# So plugin services need a real interpreter, plus a writable place for their
# pip deps — SteamOS mounts /usr read-only and marks the system Python
# externally managed (PEP 668), so installing into it is not an option.
_PLUGIN_PYTHON_MIN = (3, 11)
_PLUGIN_SYSTEM_PYTHON_NAMES = ("python3", "python3.13", "python3.12", "python3.11")

_plugin_venv_lock = threading.Lock()
# None = not resolved yet; "" = resolved to "no usable interpreter".
_plugin_venv_cache: str | None = None


@functools.lru_cache(maxsize=32)
def _python_version(exe: str) -> tuple[int, int] | None:
    """Major/minor version of ``exe``, or None when it is not runnable Python."""
    hidden: dict = {}
    if sys.platform == "win32":
        try:
            from opensquad.cli.win_process import hidden_run_kwargs

            hidden = hidden_run_kwargs()
        except Exception:  # noqa: BLE001 - a console flash must not break the probe
            hidden = {}
    try:
        r = subprocess.run(
            [exe, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
            capture_output=True,
            check=False,
            timeout=15,
            **utf8_text_kwargs(),
            **hidden,
        )
    except Exception:  # noqa: BLE001 - a broken candidate is simply not usable
        return None
    if r.returncode != 0:
        return None
    try:
        major, minor = to_text(r.stdout, encoding="utf-8").strip().split(".", 1)
        return int(major), int(minor)
    except (AttributeError, ValueError):
        return None


def _plugin_python_ok(exe: str) -> bool:
    """Version gate for a plugin interpreter.

    Windows stays exactly on 3.11: the bundle carries 3.11-compiled extension
    modules, and a newer interpreter dies with "Module use of python311.dll
    conflicts with this version of Python" when it loads them.  Linux/macOS
    have no such coupling — the interpreter never imports the bundle — so any
    3.11+ works.
    """
    version = _python_version(exe)
    if version is None:
        return False
    if sys.platform == "win32":
        return version == (3, 11)
    return version >= _PLUGIN_PYTHON_MIN


def _find_system_python() -> str | None:
    for name in _PLUGIN_SYSTEM_PYTHON_NAMES:
        found = shutil.which(name)
        if not found or _is_pyinstaller_internal_path(found):
            continue
        if _plugin_python_ok(found):
            return found
    return None


def _plugin_venv_dir() -> str:
    from opensquad.system_config import syscfg

    return os.path.join(syscfg.workspace_metadata_dir("runtime"), "plugin-python")


def _plugin_venv_python_path(venv_dir: str) -> str:
    if sys.platform == "win32":
        return os.path.join(venv_dir, "Scripts", "python.exe")
    return os.path.join(venv_dir, "bin", "python")


def _plugin_venv_python() -> str | None:
    """Interpreter for plugin services on a non-Windows frozen build.

    Reuses ``<workspace>/.opensquad/runtime/plugin-python`` when it is already
    usable, otherwise creates it once from the first supported system Python.
    Falls back to that system Python unmodified if venv creation fails — pip
    may then refuse on externally-managed environments, but the service at
    least has a real interpreter and the failure is reported.
    """
    global _plugin_venv_cache
    with _plugin_venv_lock:
        if _plugin_venv_cache is not None:
            return _plugin_venv_cache or None

        venv_dir = _plugin_venv_dir()
        venv_python = _plugin_venv_python_path(venv_dir)
        if os.path.isfile(venv_python) and _plugin_python_ok(venv_python):
            _plugin_venv_cache = venv_python
            return venv_python

        base = _find_system_python()
        if base is None:
            _log.error(
                "[Launcher] No Python >= %d.%d found for plugin services; install python3 "
                "(or set OPENSQUAD_PYTHON to one) and restart.",
                *_PLUGIN_PYTHON_MIN,
            )
            _plugin_venv_cache = ""
            return None

        try:
            os.makedirs(os.path.dirname(venv_dir), exist_ok=True)
            _log.info("[Launcher] Creating plugin Python venv at %s from %s", venv_dir, base)
            r = subprocess.run(
                [base, "-m", "venv", venv_dir],
                capture_output=True,
                check=False,
                timeout=180,
                env=_build_child_process_env(python_exe=base),
            )
            if r.returncode != 0:
                stderr = to_text(r.stderr, encoding="utf-8")[:300] if r.stderr else ""
                _log.warning("[Launcher] Plugin venv creation failed (exit %s): %s", r.returncode, stderr)
        except Exception as e:  # noqa: BLE001 - fall back to the system interpreter
            _log.warning("[Launcher] Plugin venv creation failed: %s", e)

        if os.path.isfile(venv_python) and _plugin_python_ok(venv_python):
            _plugin_venv_cache = venv_python
            return venv_python

        _log.warning(
            "[Launcher] Could not create %s; falling back to %s (pip may refuse on externally-managed environments)",
            venv_dir,
            base,
        )
        _plugin_venv_cache = base
        return base


def _reset_plugin_python_cache() -> None:
    """Test hook: forget the interpreter/venv resolved earlier in this process."""
    global _plugin_venv_cache
    with _plugin_venv_lock:
        _plugin_venv_cache = None
    _python_version.cache_clear()


def _resolve_packaged_python_executable() -> str | None:
    """Pick Python for agent/plugin child processes in frozen desktop builds."""
    from opensquad.agent_runtime import resolve_bundled_agent_python

    bundled = resolve_bundled_agent_python()
    if bundled:
        return bundled

    override = os.environ.get("OPENSQUAD_PYTHON") or os.environ.get("OPENSQUAD_AGENT_PYTHON")
    if override:
        override = os.path.abspath(override)
        if os.path.isfile(override):
            return override

    # Non-Windows bundles have no Agent Python at all, so this is the only path
    # that can make plugin services runnable on Linux/macOS.
    if getattr(sys, "frozen", False) and sys.platform != "win32":
        return _plugin_venv_python()

    # Windows: prefer 3.11 — the bundle is 3.11-compiled, so only 3.11 is safe.
    # 3.12/3.13+ crash with "Module use of python311.dll conflicts with this
    # version of Python" if they load _internal/ extension modules.
    if sys.platform == "win32":
        py_launcher = shutil.which("py")
        if py_launcher:
            for ver in ("3.11",):
                try:
                    from opensquad.cli.win_process import hidden_run_kwargs

                    # Force the probe child to speak UTF-8 on both ends: the
                    # printed path can contain non-ASCII characters (Chinese
                    # user names / folders), and a cp936-vs-utf-8 mismatch
                    # either garbles it or kills the reader thread outright.
                    _probe_env = {
                        **os.environ,
                        "PYTHONUTF8": "1",
                        "PYTHONIOENCODING": "utf-8",
                    }
                    proc = subprocess.run(
                        [py_launcher, f"-{ver}", "-c", "import sys; print(sys.executable)"],
                        capture_output=True,
                        env=_probe_env,
                        **utf8_text_kwargs(),
                        timeout=10,
                        **hidden_run_kwargs(),
                    )
                except Exception:
                    continue
                if proc.returncode == 0:
                    exe = proc.stdout.strip()
                    if exe and os.path.isfile(exe):
                        return exe

    for name in ("python3.11", "python311"):
        found = shutil.which(name)
        if found and _plugin_python_ok(found):
            return found
    return None


def _same_interpreter(a: str | None, b: str | None) -> bool:
    """True when both paths name the same interpreter executable."""
    if not a or not b:
        return False
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _child_python_executable() -> str | None:
    """Python interpreter for agent/plugin child processes.

    In a PyInstaller bundle ``sys.executable`` is ``run.exe`` and cannot run
    ``python -m opensquad.agents_boot`` or plugin ``service/main.py`` scripts.
    Spawning ``run.exe`` without ``--service`` would start another gateway on
    port 9555, which looks like a backend crash loop and breaks agent startup.
    Prefer a system Python when packaged.
    """
    if not getattr(sys, "frozen", False):
        return sys.executable
    return _resolve_packaged_python_executable()


def _build_child_process_env(
    extra: dict[str, str] | None = None,
    *,
    python_exe: str | None = None,
) -> dict[str, str]:
    """Environment for agent/plugin subprocesses.

    Strip PyInstaller ``_internal`` dirs from PATH on Windows so a system Python
    (e.g. 3.13) does not load ``python311.dll`` from the bundled backend and crash
    with ``Module use of python311.dll conflicts with this version of Python``.

    ``python_exe`` is the interpreter the child will actually run.  When it is a
    *different* interpreter than this launcher, PYTHONPATH is cleared instead of
    being seeded with the launcher's own package tree: those entries were
    compiled for/installed in the launcher's interpreter (3.12 site-packages,
    its own ``opensquad`` checkout), and a child on another interpreter either
    ignores them or loads ABI-incompatible copies of packages it has installed
    itself.  Omit ``python_exe`` (or pass this process's interpreter) to keep the
    historical behaviour agents rely on.
    """
    child_env = os.environ.copy()
    if getattr(sys, "frozen", False):
        # Another ``run.exe`` child (--service agent/launcher).  Do NOT set
        # PYTHONUTF8/PYTHONIOENCODING here — run.py reconfigures streams directly
        # and documents that these env vars can crash PyInstaller boot (site.py).
        child_env.pop("PYTHONUTF8", None)
        child_env.pop("PYTHONIOENCODING", None)
    else:
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env["PYTHONUTF8"] = "1"
    if sys.platform == "win32":
        if child_env.get("PATH"):
            child_env["PATH"] = _sanitize_path_for_child(child_env["PATH"])
        child_env.pop("PYTHONHOME", None)

    # PyInstaller's Linux bootloader prepends the bundle dir to LD_LIBRARY_PATH
    # and does not restore it, so every child inherits a search path that
    # resolves libssl/libcrypto to the old copies under _internal/.
    sanitize_library_path(child_env)

    install_dir = syscfg.get_builtin_root()
    if getattr(sys, "frozen", False):
        # Do NOT put _internal/ on PYTHONPATH. The Agent Python's _pth file
        # ignores PYTHONPATH anyway, and a system-Python fallback would pick
        # up the loose uvicorn/fastapi copies under _internal/ WITHOUT their
        # transitive deps (click, annotated_doc, ...), crashing the service
        # with ModuleNotFoundError. Service entry scripts manage sys.path
        # themselves (append _project_root in frozen mode so site-packages
        # wins). Frozen run.exe children (agent processes) get their imports
        # from the PYZ archive, not from PYTHONPATH.
        child_env["PYTHONPATH"] = ""
        ws = (
            os.environ.get("OPENSQUAD_WORKSPACE", "").strip()
            or os.environ.get("OPENSQUAD_USER_DATA", "").strip()
            or os.environ.get("OPENSQUAD_APP_DATA", "").strip()
        )
        if ws:
            ws_abs = os.path.abspath(ws)
            child_env.setdefault("OPENSQUAD_WORKSPACE", ws_abs)
            child_env.setdefault("OPENSQUAD_USER_DATA", ws_abs)
            app_data = os.environ.get("OPENSQUAD_APP_DATA", "").strip()
            if app_data:
                child_env.setdefault("OPENSQUAD_APP_DATA", os.path.abspath(app_data))
    else:
        # Dev / non-frozen: keep workspace env in sync with the parent launcher
        # so agents resolve private model_cards from the same workspace as the UI.
        ws = (
            os.environ.get("OPENSQUAD_WORKSPACE", "").strip()
            or os.environ.get("OPENSQUAD_USER_DATA", "").strip()
            or os.environ.get("OPENSQUAD_APP_DATA", "").strip()
        )
        if not ws:
            try:
                ws = syscfg.get_workspace()
            except Exception:
                ws = ""
        if ws:
            ws_abs = os.path.abspath(ws)
            child_env.setdefault("OPENSQUAD_WORKSPACE", ws_abs)
            child_env.setdefault("OPENSQUAD_USER_DATA", ws_abs)

        existing_pp = child_env.get("PYTHONPATH", "")
        if python_exe and not _same_interpreter(python_exe, sys.executable):
            # Foreign interpreter — see the docstring. This launcher's paths
            # mean nothing to it (see the frozen branch above for the same
            # reasoning) and can shadow its own installed packages.
            child_env["PYTHONPATH"] = ""
            _log.debug(
                "[Launcher] Clearing PYTHONPATH for child interpreter %s (launcher runs %s)",
                python_exe,
                sys.executable,
            )
        else:
            child_env["PYTHONPATH"] = (install_dir + os.pathsep + existing_pp) if existing_pp else install_dir

    if extra:
        child_env.update(extra)
    return child_env


# Backward-compatible alias for plugin service spawns.
def _plugin_python_executable() -> str:
    """Interpreter for plugin HTTP services.

    Prefer the OpenSquad Agent Python runtime when available. Dev project
    ``.venv`` (especially Anaconda-based) often breaks native wheels such as
    ``onnxruntime`` with DLL init failures, while Agent Python is the supported
    target for plugin services in both frozen and source launches.
    """
    packaged = _resolve_packaged_python_executable()
    if packaged:
        return packaged
    return _child_python_executable() or sys.executable


def _plugin_python_failure_reason() -> str:
    """Non-empty when plugin services have no interpreter of their own.

    In a frozen build ``sys.executable`` is the bundle binary.  Handing it a
    service script does not run Python: the bundle entry point ignores unknown
    arguments and falls through to gateway startup, so the "service" either
    fights the gateway for :9555 or exits — with no plugin log and nothing
    listening on its port.  Callers must refuse to spawn in that case instead
    of producing that silent failure.
    """
    if not getattr(sys, "frozen", False):
        return ""
    exe = _plugin_python_executable()
    try:
        if os.path.normcase(os.path.abspath(exe)) != os.path.normcase(os.path.abspath(sys.executable)):
            return ""
    except OSError:
        return ""
    return (
        "No Python 3.11+ interpreter for plugin services. Install python3 "
        "(3.11 or newer) or set OPENSQUAD_PYTHON to one, then restart; the "
        "bundled application binary cannot execute plugin service scripts."
    )


from opensquad._storage.json_io import read_json as _read_json
from opensquad.system_config import syscfg

# ── Constants ──
MAX_RESTART_ATTEMPTS = 5
RESTART_COOLDOWN = 3  # seconds (base; actual uses exponential backoff)
RESTART_BACKOFF_SCHEDULE = [3, 6, 12, 30, 60]
STABLE_RESET_SECONDS = 300

# Circuit breaker constants
CIRCUIT_BREAKER_MAX_FAILS = 5  # consecutive failures before opening
CIRCUIT_BREAKER_COOLDOWN = 60  # seconds to stay open before half-open retry
CIRCUIT_BREAKER_HALF_OPEN_MAX = 1  # max half-open retries before staying open
CIRCUIT_BREAKER_RESET_SECONDS = 300  # stable uptime before fully resetting circuit

# Permanent failure indicators (retrying these is pointless)
PERMANENT_FAILURE_SIGNALS = {
    "EADDRINUSE",
    "EACCES",
    "ENOENT",
    "ECONNREFUSED",
    "Address already in use",
    "Permission denied",
    "No such file or directory",
    "Cannot assign requested address",
}
LOG_BUFFER_SIZE = 500
MANAGEMENT_PORT = syscfg.port("launcher")
RUNTIME_REGISTRY_DIR = syscfg.workspace_metadata_dir("runtime")

# Project root (same as launcher.py)
import contextlib

import opensquad

BOOT_SCRIPT_DIR = os.path.dirname(os.path.abspath(opensquad.__file__))
BOOT_MODULE = "opensquad.agents_boot"
PROJECT_ROOT = syscfg.project_root()

# ── Global process tables (shared with launcher.py) ──
# These are populated by launcher.py main() and read by ManagementHandler
_processes: dict[str, "AgentProcess"] = {}
_plugin_services: dict[str, "PluginServiceProcess"] = {}

# Global reentrant lock protecting _processes, _plugin_services, and all
# launcher shared state (task heartbeats, stalled set).  Acquired by
# launcher.py for the same dicts.
_launcher_state_lock = threading.RLock()


def get_launcher_state_lock() -> threading.RLock:
    return _launcher_state_lock


def set_process_tables(procs: dict, plugin_svcs: dict):
    """Inject the process tables from launcher.py (called once at startup)."""
    global _processes, _plugin_services
    _processes = procs
    _plugin_services = plugin_svcs


# NOTE: _read_json is now imported from opensquad._storage.json_io

MAX_RESTART_ATTEMPTS = 5
RESTART_COOLDOWN = 3  # seconds (base; actual uses exponential backoff)
RESTART_BACKOFF_SCHEDULE = [3, 6, 12, 30, 60]  # Exponential backoff seconds per restart attempt
STABLE_RESET_SECONDS = 300  # Reset restart_count after 5 minutes of stable running
LOG_BUFFER_SIZE = 500  # keep last N lines per agent
MANAGEMENT_PORT = syscfg.port("launcher")
RUNTIME_REGISTRY_DIR = syscfg.workspace_metadata_dir("runtime")

# Workspace migration background task status table (shared across requests)
_workspace_migration_tasks: dict = {}

# Event signaled when the background *light* plugin dependency batch finishes
# (success or failure). Services whose deps are all heavy (whisper/torch/…)
# skip this wait and install themselves in _install_dependencies().
_plugin_deps_ready = threading.Event()

# Serialize pip/uv installs across parallel PluginServiceProcess.start() calls.
_pip_install_lock = threading.Lock()

# Packages that pull huge transitive deps — excluded from the startup batch
# and installed only when the owning service starts.
_HEAVY_PACKAGES = frozenset(
    {
        "whisper",
        "openai-whisper",
        "torch",
        "torchvision",
        "torchaudio",
        "transformers",
        "playwright",
    }
)


def is_port_in_use(port: int) -> bool:
    """Check whether a local port is in use"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def check_port_conflict(config: dict) -> str:
    """
    Check whether config.web_server.port conflicts with a running agent or system process.
    Returns an error message string; returns empty string if no conflict.
    Only checks when port is explicitly specified; if port is omitted, the system auto-assigns one.
    """
    port = config.get("web_server", {}).get("port")
    if not port:
        return ""

    # Check whether it is occupied by another alive agent
    with _launcher_state_lock:
        for agent_name, ap in _processes.items():
            if ap.is_alive() and ap.actual_port == port:
                return (
                    f"Port {port} is already used by Agent '{agent_name}'. "
                    "Please change web_server.port to another value, or remove the port field to let the system auto-assign a free port."
                )

    # Check whether it is occupied by another system process
    if is_port_in_use(port):
        return (
            f"Port {port} is already used by another system process. "
            "Please change web_server.port to another value, or remove the port field to let the system auto-assign a free port."
        )

    return ""


def find_available_port(start_port: int, exclude_ports: list[int] | None = None) -> int:
    """Find the first available free port starting from start_port"""
    port = start_port
    exclude = set(exclude_ports or [])
    while port < 65535:
        if port not in exclude and not is_port_in_use(port):
            return port
        port += 1
    return start_port


def _ensure_runtime_registry_dir():
    with contextlib.suppress(Exception):
        os.makedirs(RUNTIME_REGISTRY_DIR, exist_ok=True)


def _registry_path(kind: str, identifier: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", identifier)
    return os.path.join(RUNTIME_REGISTRY_DIR, f"{kind}_{safe}.json")


def _write_runtime_registry(kind: str, identifier: str, payload: dict):
    _ensure_runtime_registry_dir()
    p = _registry_path(kind, identifier)
    try:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        _log.error(f"[Launcher] Failed to write runtime registry {p}: {e}")


def _remove_runtime_registry(kind: str, identifier: str):
    p = _registry_path(kind, identifier)
    try:
        if os.path.exists(p):
            os.remove(p)
    except Exception as e:
        _log.error(f"[Launcher] Failed to remove runtime registry {p}: {e}")


def _terminate_pid_tree(pid: int) -> bool:
    """Terminate only the target process tree, never wildcard-kill python/node."""
    if not pid or pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
            return True
        try:
            os.killpg(pid, signal.SIGTERM)
            return True
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
                return True
            except Exception:
                return False
    except Exception:
        return False


def _kill_port_owner(port: int) -> bool:
    """Kill any process holding the given port. Returns True if a process was killed."""
    if not port or port <= 0:
        return False
    try:
        if sys.platform == "win32":
            # netstat can hang indefinitely on Windows under heavy connection
            # tables; bound it so the launcher main thread never stalls here
            # (a stalled netstat previously froze Phase 7a and skipped Phase 8
            # agent auto-start entirely).
            result = subprocess.run(
                ["netstat", "-ano"],
                capture_output=True,
                check=False,
                timeout=8,
                **native_text_kwargs(),
            )
            for line in result.stdout.splitlines():
                if f":{port}" in line and "LISTENING" in line:
                    parts = line.split()
                    pid_str = parts[-1]
                    try:
                        pid = int(pid_str)
                        _log.warning(f"[Launcher] Found stale port {port} held by PID {pid}, killing...")
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(pid)],
                            capture_output=True,
                            check=False,
                            timeout=10,
                        )
                        import time

                        time.sleep(1)
                        return True
                    except ValueError:
                        pass
        else:
            result = subprocess.run(
                ["lsof", "-ti", f":{port}"],
                capture_output=True,
                check=False,
                **native_text_kwargs(),
            )
            if result.stdout.strip():
                for pid_str in result.stdout.strip().splitlines():
                    try:
                        pid = int(pid_str)
                        _log.warning(f"[Launcher] Found stale port {port} held by PID {pid}, killing...")
                        os.kill(pid, signal.SIGKILL)
                        return True
                    except Exception:
                        pass
    except Exception:
        pass
    return False


def _pid_exists(pid: int) -> bool:
    """Check if a process with the given PID exists.
    Performance: uses psutil (in-memory) instead of spawning a tasklist subprocess."""
    if not pid or pid <= 0:
        return False
    try:
        import psutil

        return psutil.pid_exists(pid)
    except ImportError:
        pass
    # Fallback for non-Windows or if psutil unavailable
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _pid_command_line(pid: int) -> str:
    try:
        import psutil

        return " ".join(psutil.Process(int(pid)).cmdline())
    except Exception:
        return ""


def _pid_is_agent_boot(pid: int, agent_dir: str) -> bool:
    """True when *pid* looks like an agents_boot for *agent_dir*."""
    cmd = _pid_command_line(pid).lower()
    if not cmd:
        return False
    needle = os.path.normcase(os.path.abspath(agent_dir)).lower()
    if needle and needle in os.path.normcase(cmd):
        return True
    return ("agents_boot" in cmd or "--service agent" in cmd or "--agent-dir" in cmd) and os.path.basename(
        agent_dir
    ).lower() in cmd


def reap_stale_agent_boot_lock(agent_dir: str, keep_pid: int | None = None) -> None:
    """Drop leftover ``agents_boot.lock`` so auto-start is not blocked.

    A previous launcher crash / force-kill leaves the lock file and often the
    orphan process. The next spawn then hits the single-instance guard and
    exits 0 — UI shows the agent never started.
    """
    lock_path = os.path.join(agent_dir, "data", "agents_boot.lock")
    if not os.path.isfile(lock_path):
        return
    owner = 0
    try:
        with open(lock_path, encoding="utf-8") as f:
            owner = int(f.read().strip() or "0")
    except Exception:
        owner = 0
    if owner and keep_pid and owner == keep_pid:
        return
    if owner and _pid_exists(owner) and _pid_is_agent_boot(owner, agent_dir):
        _log.info(
            "[Launcher] Reaping leftover agent process (pid %s) holding %s",
            owner,
            lock_path,
        )
        _terminate_pid_tree(owner)
    try:
        os.remove(lock_path)
    except OSError:
        pass


def _read_runtime_registry() -> list[dict]:
    _ensure_runtime_registry_dir()
    items: list[dict] = []
    try:
        for name in os.listdir(RUNTIME_REGISTRY_DIR):
            if not name.endswith(".json"):
                continue
            path = os.path.join(RUNTIME_REGISTRY_DIR, name)
            try:
                with open(path, encoding="utf-8") as f:
                    payload = json.load(f)
                payload["_registry_file"] = path
                payload["_kind"] = (
                    "agent" if name.startswith("agent_") else "plugin" if name.startswith("plugin_") else "unknown"
                )
                items.append(payload)
            except Exception:
                continue
    except Exception:
        pass
    return items


def _cleanup_runtime_registry(force_kill: bool = False, *, preview: bool = False) -> dict:
    cleaned = 0
    killed = 0
    remaining = []
    entries = _read_runtime_registry()
    for entry in entries:
        pid = entry.get("pid")
        kind = entry.get("_kind", "unknown")
        identifier = entry.get("agent_id") or entry.get("plugin_id") or "unknown"
        alive = _pid_exists(int(pid)) if pid else False
        managed = False
        if kind == "agent":
            with _launcher_state_lock:
                managed = any(ap.agent_id == identifier for ap in _processes.values())
        elif kind == "plugin":
            managed = identifier in _plugin_services

        if not alive:
            if not preview:
                _remove_runtime_registry(kind, identifier)
            cleaned += 1
            continue

        # A different launcher can own a live process. Periodic list calls and
        # ordinary cleanup may prune only dead registry entries.
        if force_kill and not preview and not managed and _terminate_pid_tree(int(pid)):
            killed += 1
            _remove_runtime_registry(kind, identifier)
            cleaned += 1
            continue

        entry["alive"] = alive
        entry["managed"] = managed
        remaining.append(entry)

    return {
        "cleaned": cleaned,
        "killed": killed,
        "remaining": remaining,
    }


class AgentProcess:
    """Manages a single Agent child process"""

    # P0-2: Health check config
    HEALTH_CHECK_INTERVAL = 10  # seconds between probes
    HEALTH_CHECK_TIMEOUT = 5  # seconds before probe is considered failed
    HEALTH_CHECK_FAIL_THRESHOLD = 6  # consecutive failures before restart (was 3 → 6 for multi-agent concurrent boot)
    HEALTH_CHECK_INITIAL_DELAY = (
        5  # short grace before first probe — the agent's health server is up
        # within ~1s of boot (stdlib thread in agents_boot). Was 60s, which
        # left every agent "health unknown" for a full minute and hid hangs;
        # port discovery in _health_monitor_loop retries quickly until the
        # server appears, so a long MCP/plugin init is not misread as failure.
    )

    def __init__(self, agent_dir: str, config: dict):
        self.agent_dir = agent_dir
        self.dir_name = os.path.basename(agent_dir)
        self.config = config
        self.agent_id = config.get("agent_id", self.dir_name)
        self.agent_name = config.get("agent_name", self.agent_id)
        self.process: subprocess.Popen | None = None
        self.restart_count = 0
        self.should_run = False  # Changed to False; explicitly set by start()
        self._log_thread: threading.Thread | None = None
        self.log_buffer: deque = deque(maxlen=LOG_BUFFER_SIZE)
        self.started_at: str | None = None
        self.actual_port = config.get("web_server", {}).get("port")
        self._last_stable_time: float = 0.0  # Timestamp when agent last became stable (for restart_count reset)

        # P0-2: Health check state
        self._health_port: int | None = None
        self._health_thread: threading.Thread | None = None
        self._stop_health = threading.Event()
        self._health_fail_count = 0
        self._last_health_ok: bool | None = None
        self._last_health_time: float | None = None

    def start(self, allocated_ports: list[int] | None = None):
        """Start the child process"""
        if self.process and self.process.poll() is None:
            _log.warning(f"[Launcher] {self.agent_name} already running (PID: {self.process.pid})")
            return False

        reap_stale_agent_boot_lock(self.agent_dir)

        # Dynamic port assignment: use configured port if available; auto-find a free port if occupied or not configured
        target_port = self.config.get("web_server", {}).get("port")
        if not target_port or is_port_in_use(target_port):
            if target_port and is_port_in_use(target_port):
                _log.warning(f"[Launcher] Port {target_port} in use, auto-assigning for {self.agent_name}")
            new_port = find_available_port(8001, exclude_ports=allocated_ports)
            target_port = new_port

        self.actual_port = target_port

        python_exe = _child_python_executable()
        if python_exe is None and not getattr(sys, "frozen", False):
            _log.error(
                "[Launcher] Cannot start %s: install the Agent Python runtime via the "
                "desktop setup wizard (%%LOCALAPPDATA%%\\OpenSquad\\runtime) or set "
                "OPENSQUAD_PYTHON to python.exe.",
                self.agent_name,
            )
            return False

        # Frozen mode: use the bundled run.exe itself to run the agent (it has
        # the full opensquad package in its PYZ).  An external Python cannot
        # import opensquad because PyInstaller puts .py into the PYZ archive,
        # not onto disk.  Non-frozen: use the venv/system Python with -m.
        if getattr(sys, "frozen", False):
            cmd = [
                sys.executable,
                "--service",
                "agent",
                "--agent-dir",
                self.agent_dir,
                "--port",
                str(target_port),
            ]
        else:
            cmd = [
                python_exe,
                "-m",
                BOOT_MODULE,
                "--agent-dir",
                self.agent_dir,
                "--port",
                str(target_port),
            ]

        child_env = _build_child_process_env(
            {
                "OPENSQUAD_AGENT_ID": self.agent_id,
                "OPENSQUAD_AGENT_DIR": self.agent_dir,
                "OPENSQUAD_LAUNCHER_PORT": str(MANAGEMENT_PORT),  # for task_watch heartbeat
                # Private model cards / agents data live in the workspace — never src/.
                "OPENSQUAD_WORKSPACE": syscfg.get_workspace(),
                "OPENSQUAD_USER_DATA": syscfg.get_workspace(),
            },
            python_exe=python_exe,
        )
        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

        self.process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=PROJECT_ROOT,
            env=child_env,
            bufsize=1,  # line-buffered
            creationflags=creationflags,
        )

        # Drain the child's output *before* anything logs. The pipe holds only
        # a few KiB (4 KiB on Windows); if the child fills it, its next write
        # blocks — and when that write is a log call it blocks holding
        # logging's handler lock, so every thread that logs stalls with it.
        # That includes this one, which would never reach the line below: the
        # forwarding thread must already be running for the child to be able to
        # keep writing. (2026-09-28 freeze.)
        self._log_thread = threading.Thread(target=self._forward_logs, daemon=True, name=f"log-{self.agent_id}")
        self._log_thread.start()

        self.should_run = True
        self.restart_count = 0
        self.started_at = datetime.now().isoformat()

        _write_runtime_registry(
            "agent",
            self.agent_id,
            {
                "agent_id": self.agent_id,
                "agent_name": self.agent_name,
                "pid": self.process.pid,
                "port": target_port,
                "agent_dir": self.agent_dir,
                "started_at": self.started_at,
            },
        )

        _log.info(f"[Launcher] Started {self.agent_name} on Port {target_port} (PID: {self.process.pid})")

        # P0-2: Start health-check monitor after a brief delay (let Agent boot its health server)
        self._stop_health.clear()
        self._health_fail_count = 0
        self._health_port = None
        if self._health_thread and self._health_thread.is_alive():
            self._health_thread.join(timeout=1)
        self._health_thread = threading.Thread(
            target=self._health_monitor_loop,
            daemon=True,
            name=f"health-agent-{self.agent_id}",
        )
        self._health_thread.start()
        return True

    def stop(self):
        """Stop the child process (safe: target PID tree only)."""
        self.should_run = False
        # P0-2: Stop health monitor first
        self._stop_health.set()
        if self._health_thread and self._health_thread.is_alive():
            self._health_thread.join(timeout=2)
            self._health_thread = None
        if self.process and self.process.poll() is None:
            pid = self.process.pid
            _log.info(f"[Launcher] Stopping {self.agent_name} (PID: {pid})...")
            _terminate_pid_tree(pid)
            try:
                self.process.wait(timeout=8)
            except Exception:
                with contextlib.suppress(Exception):
                    self.process.kill()
                self.process.wait()
            _remove_runtime_registry("agent", self.agent_id)
            _log.info(f"[Launcher] {self.agent_name} stopped.")
            return True
        _remove_runtime_registry("agent", self.agent_id)
        return False

    def is_alive(self) -> bool:
        """Check whether the process is alive"""
        return self.process is not None and self.process.poll() is None

    def try_restart(self) -> bool:
        """Attempt to restart with exponential backoff."""
        if not self.should_run:
            return False
        if self.restart_count >= MAX_RESTART_ATTEMPTS:
            _log.error(f"[Launcher] {self.agent_name} exceeded max restarts ({MAX_RESTART_ATTEMPTS}), giving up.")
            return False

        self.restart_count += 1
        # Exponential backoff: use schedule or cap at last value
        backoff_idx = min(self.restart_count - 1, len(RESTART_BACKOFF_SCHEDULE) - 1)
        wait_seconds = RESTART_BACKOFF_SCHEDULE[backoff_idx]
        _log.info(
            f"[Launcher] Restarting {self.agent_name} (attempt {self.restart_count}/{MAX_RESTART_ATTEMPTS}, backoff {wait_seconds}s)..."
        )
        time.sleep(wait_seconds)
        # Get all currently allocated dynamic ports to avoid conflicts on restart
        with _launcher_state_lock:
            used_ports = [ap.actual_port for ap in _processes.values() if ap.is_alive()]
        self.start(allocated_ports=used_ports)
        self._last_stable_time = time.time()  # Reset stable timer on restart
        return True

    def get_status(self) -> dict:
        """Return process status information"""
        cfg = self.config if isinstance(self.config, dict) else {}
        ui = cfg.get("ui") if isinstance(cfg.get("ui"), dict) else {}
        return {
            "dir_name": self.dir_name,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "alive": self.is_alive(),
            "pid": self.process.pid if self.process and self.process.poll() is None else None,
            "port": self.actual_port,  # Return actual port
            "should_run": self.should_run,
            "restart_count": self.restart_count,
            "started_at": self.started_at,
            "config": self.config,
            "auto_start_on_boot": bool(ui.get("auto_start_on_boot", False)),
            "health_ok": self._last_health_ok,
            "health_port": self._health_port,
        }

    def get_logs(self, lines: int = 200) -> list[str]:
        """Return the last N lines of logs"""
        buf = list(self.log_buffer)
        return buf[-lines:]

    def reload_config(self):
        """Re-read config.json from disk"""
        config_path = os.path.join(self.agent_dir, "config.json")
        try:
            self.config = _read_json(config_path)
            self.agent_id = self.config.get("agent_id", self.dir_name)
            self.agent_name = self.config.get("agent_name", self.agent_id)
        except Exception as e:
            _log.info(f"[Launcher] Failed to reload config for {self.dir_name}: {e}")

    def restart(self) -> bool:
        """Clean restart: kill current process and launch a fresh one (not crash-recovery)."""
        if self.process and self.process.poll() is None:
            try:
                self.process.kill()
                self.process.wait(timeout=5)
            except Exception:
                pass
        self.restart_count = 0
        self.should_run = True
        self.start()
        return self.is_alive()

    def _forward_logs(self):
        """Forward child process output to the main console (with prefix) + store in log buffer"""
        prefix = f"[{self.agent_id}]"
        try:
            for line in self.process.stdout:
                line = line.rstrip("\n\r")
                if line:
                    ts = datetime.now().strftime("%H:%M:%S")
                    log_line = f"[{ts}] {line}"
                    self.log_buffer.append(log_line)
                    _log.info(f"{prefix} {line}")
        except (ValueError, OSError):
            # Process already closed
            pass

    # ── P0-2: Health check for Agent processes ──

    def _discover_health_port(self) -> int | None:
        """Discover the Agent's health-check port from its stdout or registry."""
        # Strategy 1: Check runtime registry for health_port field (written by Agent)
        registry = _read_runtime_registry()
        for entry in registry:
            if entry.get("agent_id") == self.agent_id and "health_port" in entry:
                return int(entry["health_port"])
        # Strategy 2: Scan stdout log buffer for '[Boot] Health server on port X'
        for line in self.log_buffer:
            match = re.search(r"Health server on port (\d+)", line)
            if match:
                return int(match.group(1))
        return None

    def _check_agent_health(self) -> bool:
        """Probe the Agent's /health endpoint. Returns True if healthy."""
        if self._health_port is None:
            self._health_port = self._discover_health_port()
        if not self._health_port:
            return False  # Not discovered yet
        try:
            from opensquad.utils.local_http import open_local

            url = f"http://127.0.0.1:{self._health_port}/health"
            # open_local: an ambient HTTP_PROXY must not intercept loopback
            # probes, or a healthy agent gets counted as failing and restarted.
            with open_local(url, timeout=self.HEALTH_CHECK_TIMEOUT) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _health_monitor_loop(self):
        """Periodically probe Agent health; restart on consecutive failures."""
        # Initial delay: let Agent boot and start its health server.
        # The agent health server is up within ~1s of boot; the only reason
        # discovery can be slow is a long MCP/plugin init, which we tolerate
        # below by retrying the port discovery WITHOUT counting failures.
        self._stop_health.wait(self.HEALTH_CHECK_INITIAL_DELAY)
        while not self._stop_health.is_set():
            alive = self.is_alive()
            if not alive:
                # Process already dead — the existing restart logic in launcher.py will handle it
                break

            if self._health_port is None:
                self._health_port = self._discover_health_port()
            if self._health_port is None:
                # Health server not up yet (agent still booting) — retry shortly,
                # but do NOT count as a failure: a cold boot with MCP/plugin
                # init can legitimately take longer than the fail threshold.
                self._stop_health.wait(2)
                continue

            healthy = self._check_agent_health()
            self._last_health_ok = healthy
            self._last_health_time = time.time()

            if healthy:
                if self._health_fail_count > 0:
                    _log.info(
                        f"[Launcher] {self.agent_name} health recovered after {self._health_fail_count} failure(s)"
                    )
                self._health_fail_count = 0
            else:
                self._health_fail_count += 1
                _log.warning(
                    f"[Launcher] {self.agent_name} health check failed ({self._health_fail_count}/{self.HEALTH_CHECK_FAIL_THRESHOLD})"
                )
                if self._health_fail_count >= self.HEALTH_CHECK_FAIL_THRESHOLD:
                    _log.error(
                        f"[Launcher] {self.agent_name} health check FAILED {self.HEALTH_CHECK_FAIL_THRESHOLD} times — triggering restart"
                    )
                    # Trigger restart on the main thread (avoid blocking this monitor)
                    threading.Thread(
                        target=self._trigger_restart,
                        daemon=True,
                        name=f"restart-{self.agent_id}",
                    ).start()
                    break

            self._stop_health.wait(self.HEALTH_CHECK_INTERVAL)

    def _trigger_restart(self):
        """Safely trigger try_restart from a background thread."""
        try:
            self.try_restart()
        except Exception as e:
            _log.error(f"[Launcher] {self.agent_name} restart failed: {e}")


def resolve_auto_start(plugin_id: str, service_cfg: dict) -> bool:
    """Should this plugin service start at boot?

    Priority: an explicit ``services.<plugin_id>.enabled`` (what the Service
    Manager's Auto toggle, and Start/Stop, persist) > the plugin manifest's own
    ``service.auto_start`` default > True.

    The boot loop used to READ the manifest key while the UI DISPLAYED the
    system_config value. For a service whose manifest ships
    ``auto_start: false`` those two disagree, and the visible one loses:
    SenseVoice showed "Auto" on (services.sensevoice.enabled=true, written by
    the toggle) yet never started, because discovery reported
    ``auto_start=False`` from plugin.json and Pass 2 required that key.
    """
    explicit = syscfg.service_enabled_or_none(plugin_id)
    if explicit is not None:
        return explicit
    return bool(service_cfg.get("auto_start", True))


class PluginServiceProcess:
    """Manages a single plugin HTTP service child process.

    Enhanced with:
      - Health check monitoring (configurable interval & endpoint)
      - Auto-restart with exponential backoff
      - Running time tracking
      - Log file persistence to disk
      - Rich status reporting (health_status, uptime, etc.)
    """

    def __init__(self, plugin_id: str, plugin_dir: str, service_cfg: dict):
        self.plugin_id = plugin_id
        self.plugin_dir = plugin_dir
        self.service_cfg = service_cfg
        self.process: subprocess.Popen | None = None
        self.restart_count = 0
        self.should_run = False
        self._log_thread: threading.Thread | None = None
        self.log_buffer: deque = deque(maxlen=LOG_BUFFER_SIZE)
        self.started_at: str | None = None
        self.port = self._resolve_port()

        # Health check
        self.health_endpoint = service_cfg.get("health_endpoint", "/health")
        self.health_check_interval = service_cfg.get("health_check_interval", 30)
        self._health_thread: threading.Thread | None = None
        self._stop_health = threading.Event()
        self._last_health_ok: bool | None = None
        self._last_health_time: float | None = None

        # Auto-restart backoff
        self._restart_backoff = service_cfg.get("restart_policy", {}).get("backoff", [3, 6, 12, 30, 60])
        self._max_restarts = service_cfg.get("restart_policy", {}).get("max_retries", MAX_RESTART_ATTEMPTS)

        # Log file persistence
        self._log_file_path: str | None = None
        self._log_file_handle: IO[str] | None = None

        # Plugin metadata (populated after discover)
        self.display_name: str | None = None
        self.plugin_type: str | None = None
        self.auto_start: bool = service_cfg.get("auto_start", False)
        self.dependencies: dict = {}  # Populated by main() from discover_plugin_services()

        # ── Circuit breaker state ──
        self._circuit_state: str = "closed"  # closed / open / half-open
        self._circuit_fail_count: int = 0  # consecutive failures
        self._circuit_open_until: float | None = None  # time.time threshold
        self._circuit_half_open_retries: int = 0  # half-open retry count

        # Per-instance lock serializing start()/stop() to prevent the
        # TOCTOU race where two threads both pass the "already running?"
        # check and spawn duplicate child processes on the same port.
        self._start_lock = threading.Lock()
        self._circuit_last_failure_time: float | None = None
        self._circuit_last_failure_reason: str = ""
        self._circuit_permanent: bool = False  # True = permanent failure, never retry
        self._circuit_was_alive: bool = False  # track alive state transitions for stable timer

        # Coarse lifecycle state for UI display. Unlike `alive` (binary
        # process.poll() check), `state` includes a `starting` transitional
        # state so the UI can distinguish "deps installing / about to spawn"
        # from "stopped". Transitions:
        #   stopped → starting (start() entered) → running (Popen ok)
        #          → error (any failure: port / deps / spawn)
        #   running → stopped (stop()) or → error (crash detected)
        #   error → starting (retry via start())
        self.state: str = "stopped"

    def _resolve_port(self) -> int:
        """Port priority: data/plugins/{id}/config.json > system_config ports > plugin.json default_port"""
        # 1. data/plugins/{id}/config.json → port
        config_path = syscfg.workspace_data_dir("plugins", self.plugin_id, "config.json")
        if os.path.isfile(config_path):
            try:
                cfg = _read_json(config_path)
                if "port" in cfg:
                    return int(cfg["port"])
            except Exception:
                pass
        # 2. system_config.json ports.{port_key}
        port_key = self.service_cfg.get("port_key", "")
        if port_key:
            try:
                return syscfg.port(port_key)
            except Exception:
                pass
        # 3. plugin.json service.default_port — if unset, service has no port (client adapter)
        return self.service_cfg.get("default_port", 0)

    def _resolve_host(self) -> str:
        """Host priority: data/plugins/{id}/config.json → plugin.json service.host → 0.0.0.0"""
        config_path = syscfg.workspace_data_dir("plugins", self.plugin_id, "config.json")
        if os.path.isfile(config_path):
            try:
                cfg = _read_json(config_path)
                if "host" in cfg:
                    return str(cfg["host"])
            except Exception:
                pass
        return self.service_cfg.get("host", "0.0.0.0")

    def _resolve_auto_start(self) -> bool:
        """Does this service start at boot? Explicit config > manifest default > True."""
        return resolve_auto_start(self.plugin_id, self.service_cfg)

    def _install_dependencies(self) -> bool:
        """Install pip dependencies declared in plugin.json before launching the service.

        Reads plugin.json fresh each time (not cached), so updated deps
        take effect on next start without requiring a Launcher restart.

        Returns True if all declared deps are importable in the plugin Python
        (either already installed or just installed). Returns False if pip
        install failed or deps are still missing — the caller should NOT
        spawn the service process in that case (it would crash with
        ModuleNotFoundError on import).
        """
        # Read fresh from plugin.json
        plugin_json_path = os.path.join(self.plugin_dir, "plugin.json")
        pip_deps = []
        if os.path.isfile(plugin_json_path):
            try:
                with open(plugin_json_path, encoding="utf-8") as f:
                    meta = json.load(f)
                pip_deps = meta.get("dependencies", {}).get("pip", [])
            except Exception:
                pass
        if not pip_deps:
            return True

        def _check_all() -> tuple[list[str], list[str]]:
            """``(deps missing, deps the probe could not decide on)``."""
            return _classify_plugin_deps(pip_deps)

        try:
            missing, unknown = _check_all()
            if unknown:
                _log.warning(
                    f"[Launcher] {self.plugin_id}: dependency probe inconclusive for {unknown} — not treated as missing"
                )
            if missing:
                _log.info(f"[Launcher] Installing dependencies for {self.plugin_id}: {missing}")
                _ensure_pip_and_install(missing, label=self.plugin_id)
                # Verify: pip may have failed silently or partially installed
                still_missing, unknown = _check_all()
                if still_missing:
                    _log.error(
                        f"[Launcher] {self.plugin_id}: dependencies still missing after install: {still_missing}"
                    )
                    self._circuit_last_failure_reason = f"Dependencies not installed: {still_missing}"
                    return False
                if unknown:
                    _log.warning(
                        f"[Launcher] {self.plugin_id}: could not verify {unknown} after install — "
                        "starting anyway (the service reports its own import errors)"
                    )

            # Playwright Chromium is ~150MB — never block service start on download.
            # Schedule a background install; first search may wait/fail until ready.
            if "playwright" in pip_deps and _plugin_python_has_module("playwright"):
                _schedule_playwright_browser_download()

            return True
        except Exception as e:
            _log.warning(f"[Launcher] Warning: Failed to install dependencies for {self.plugin_id}: {e}")
            self._circuit_last_failure_reason = f"pip install exception: {e}"
            return False

    def start(self) -> bool:
        """Start the plugin service child process.

        Serialized by ``_start_lock`` to prevent the TOCTOU race where two
        threads both pass the "already running?" check and spawn duplicate
        child processes on the same port (observed in beta.2: two websearch
        processes started 2s apart, second one EADDRINUSE → crash loop).
        """
        with self._start_lock:
            return self._start_impl()

    def _start_impl(self) -> bool:
        """Actual start logic — caller holds ``_start_lock``."""
        if self.process and self.process.poll() is None:
            _log.warning(f"[Launcher] Plugin service {self.plugin_id} already running (PID: {self.process.pid})")
            # Already running — keep state as "running" (not "error")
            self.state = "running"
            return False

        # Mark transitional state so UI can show "Starting..." while we wait
        # for deps to install / port to free / Popen to spawn. This is the
        # key fix for the user-reported "auto-start service shows Start
        # button instead of Starting..." issue.
        self.state = "starting"

        # ── Port pre-check: detect EADDRINUSE before spawning the child ──
        if self.port > 0 and is_port_in_use(self.port):
            _log.warning(f"[Launcher] Port {self.port} already in use for {self.plugin_id}, attempting to free it...")
            _kill_port_owner(self.port)
            time.sleep(1)
            if is_port_in_use(self.port):
                _log.error(
                    f"[Launcher] Port {self.port} still in use after kill for {self.plugin_id}. Circuit breaker: permanent failure."
                )
                self._circuit_permanent = True
                self._circuit_last_failure_reason = f"Port {self.port} in use and could not be freed"
                self.state = "error"
                return False

        cmd_str = self.service_cfg.get("cmd", "")
        entry = self.service_cfg.get("entry", "")
        # The interpreter this service will actually run on. Plugin services are
        # spawned with the Agent Python runtime, which is usually a *different*
        # interpreter than this launcher (see _plugin_python_executable).
        # Shell-command services (npx/node) need no Python, so don't pay for
        # interpreter resolution (a first-run venv creation on Linux) for them.
        plugin_python = sys.executable if cmd_str else _plugin_python_executable()

        if cmd_str:
            # Shell command mode: supports npx / node / any executable command
            popen_args = cmd_str
            popen_kwargs = {"shell": True}
        elif entry:
            abs_entry = os.path.join(self.plugin_dir, entry)
            if not os.path.isfile(abs_entry):
                _log.info(f"[Launcher] Plugin service entry not found: {abs_entry}")
                self.state = "error"
                return False
            popen_args = [plugin_python, abs_entry]
            popen_kwargs = {}
        else:
            _log.info(f"[Launcher] Plugin service {self.plugin_id}: neither 'cmd' nor 'entry' defined")
            self.state = "error"
            return False

        # A script-based service needs a real interpreter. Refuse before the
        # 300s dependency wait when the only "Python" is the frozen bundle
        # itself — otherwise spawning it starts a second gateway and the
        # service dies with no log and no port (the silent-death report).
        if entry:
            reason = _plugin_python_failure_reason()
            if reason:
                _log.error(f"[Launcher] {self.plugin_id}: {reason}")
                self._record_start_failure(reason)
                # Installing a Python is a user action; retrying in a loop only
                # spawns gateways. Manual "Start" still works after the install.
                self._circuit_trip(reason, permanent=True)
                self.state = "error"
                return False

        # Wait for the *light* dependency batch only when this service needs
        # packages from that batch. Heavy-only services (whisper/torch) skip
        # and install themselves below so they never block each other.
        plugin_json_path = os.path.join(self.plugin_dir, "plugin.json")
        _start_pip_deps: list = []
        if os.path.isfile(plugin_json_path):
            try:
                with open(plugin_json_path, encoding="utf-8") as f:
                    _start_pip_deps = json.load(f).get("dependencies", {}).get("pip", []) or []
            except Exception:
                _start_pip_deps = []
        if not _start_pip_deps and isinstance(self.dependencies, dict):
            _start_pip_deps = self.dependencies.get("pip", []) or []

        if _pip_deps_need_light_batch(_start_pip_deps) and not _plugin_deps_ready.is_set():
            _log.info(f"[Launcher] {self.plugin_id}: waiting for light plugin dependency batch...")
            _plugin_deps_ready.wait(timeout=300)
            if not _plugin_deps_ready.is_set():
                _log.error(
                    f"[Launcher] {self.plugin_id}: light dependency batch did not finish in 300s, aborting start"
                )
                self._circuit_last_failure_reason = "Light dep install timeout (300s)"
                self.state = "error"
                return False

        # Install pip dependencies before launching (safety net for hot-installed plugins).
        # Returns False if deps are still missing after install attempt — do NOT
        # spawn the service in that case (it would crash immediately with
        # ModuleNotFoundError and trigger the circuit breaker restart loop).
        if not self._install_dependencies():
            reason = self._circuit_last_failure_reason or "dependencies not installed"
            _log.error(
                f"[Launcher] {self.plugin_id}: dependencies not available, refusing to start "
                "(would crash with ModuleNotFoundError). Reason: " + reason
            )
            self._record_start_failure(reason)
            self._circuit_trip(reason, permanent=False)
            self.state = "error"
            return False

        child_env = _build_child_process_env(
            {
                "OPENSQUAD_WORKSPACE": syscfg.get_workspace(),
                "PORT": str(self.port),
                **self.service_cfg.get("env", {}),
            },
            python_exe=plugin_python,
        )
        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

        # Open log file for persistence
        self._open_log_file()

        self.process = subprocess.Popen(
            popen_args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=PROJECT_ROOT,
            env=child_env,
            bufsize=1,
            creationflags=creationflags,
            **popen_kwargs,
        )

        # Same ordering as AgentProcess.start: drain the child's output before
        # any log call, or a full pipe can wedge the whole launcher. See
        # the comment there for the full chain.
        self._log_thread = threading.Thread(target=self._forward_logs, daemon=True, name=f"log-svc-{self.plugin_id}")
        self._log_thread.start()

        self.should_run = True
        self.restart_count = 0
        self.state = "running"
        self.started_at = datetime.now().isoformat()
        _write_runtime_registry(
            "plugin",
            self.plugin_id,
            {
                "plugin_id": self.plugin_id,
                "pid": self.process.pid,
                "port": self.port,
                "plugin_dir": self.plugin_dir,
                "started_at": self.started_at,
            },
        )
        _log.info(f"[Launcher] Started plugin service {self.plugin_id} on port {self.port} (PID: {self.process.pid})")

        # Start health check monitor (only for services that have a port)
        if self.port > 0:
            self._start_health_monitor()

        return True

    def stop(self) -> bool:
        """Stop the plugin service child process (safe: target PID tree only)."""
        self.should_run = False
        self._stop_health.set()
        if self._health_thread and self._health_thread.is_alive():
            self._health_thread.join(timeout=2)
            self._health_thread = None
        if self.process and self.process.poll() is None:
            pid = self.process.pid
            _log.info(f"[Launcher] Stopping plugin service {self.plugin_id} (PID: {pid})...")
            _terminate_pid_tree(pid)
            try:
                self.process.wait(timeout=8)
            except Exception:
                with contextlib.suppress(Exception):
                    self.process.kill()
                self.process.wait()
            # Safety net: kill the port owner in case the process escaped the tree
            if self.port:
                _kill_port_owner(self.port)
            _remove_runtime_registry("plugin", self.plugin_id)
            self._close_log_file()
            self.state = "stopped"
            _log.info(f"[Launcher] Plugin service {self.plugin_id} stopped.")
            return True
        _remove_runtime_registry("plugin", self.plugin_id)
        self._close_log_file()
        self.state = "stopped"
        return False

    def is_alive(self) -> bool:
        """Check whether the process is alive"""
        return self.process is not None and self.process.poll() is None

    # ── Circuit breaker helpers ──

    def _circuit_trip(self, reason: str, permanent: bool = False):
        """Open the circuit breaker — stop all restart attempts."""
        self._circuit_state = "open"
        self._circuit_fail_count += 1
        self._circuit_last_failure_time = time.time()
        self._circuit_last_failure_reason = reason
        self._circuit_permanent = permanent
        self._circuit_half_open_retries = 0
        if permanent:
            self._circuit_open_until = None  # Never auto-recover
            _log.error(f"[Launcher] Circuit OPEN (permanent) for {self.plugin_id}: {reason}")
        else:
            cooldown = CIRCUIT_BREAKER_COOLDOWN * min(self._circuit_fail_count, 5)
            self._circuit_open_until = time.time() + cooldown
            _log.warning(f"[Launcher] Circuit OPEN for {self.plugin_id} ({cooldown}s): {reason}")

    def _circuit_allow_retry(self) -> bool:
        """Check whether the circuit allows a retry attempt."""
        if self._circuit_permanent:
            return False
        if self._circuit_state == "closed":
            return True
        if self._circuit_state == "open":
            if self._circuit_open_until and time.time() >= self._circuit_open_until:
                self._circuit_state = "half-open"
                _log.info(f"[Launcher] Circuit HALF-OPEN for {self.plugin_id}, allowing trial retry")
                return True
            remaining = 0
            if self._circuit_open_until:
                remaining = int(self._circuit_open_until - time.time())
            _log.info(f"[Launcher] Circuit OPEN for {self.plugin_id}, skipping restart ({remaining}s remaining)")
            return False
        if self._circuit_state == "half-open":
            if self._circuit_half_open_retries >= CIRCUIT_BREAKER_HALF_OPEN_MAX:
                _log.warning(f"[Launcher] Circuit half-open retries exhausted for {self.plugin_id}, reopening")
                self._circuit_state = "open"
                self._circuit_open_until = time.time() + CIRCUIT_BREAKER_COOLDOWN
                return False
            self._circuit_half_open_retries += 1
            return True
        return False

    def _circuit_report_success(self):
        """Report a successful start — reset circuit breaker."""
        self._circuit_state = "closed"
        self._circuit_fail_count = 0
        self._circuit_half_open_retries = 0
        self._circuit_open_until = None
        self._circuit_permanent = False
        self._circuit_last_failure_reason = ""
        self._circuit_last_failure_time = None
        _log.info(f"[Launcher] Circuit CLOSED for {self.plugin_id}: healthy")

    def _circuit_check_permanent_failure(self, error_text: str) -> bool:
        """Check if an error indicates a permanent failure."""
        return any(signal.lower() in error_text.lower() for signal in PERMANENT_FAILURE_SIGNALS)

    def try_restart(self) -> bool:
        """Attempt to restart (with circuit breaker)."""
        if not self.should_run:
            return False
        # Check circuit breaker
        if not self._circuit_allow_retry():
            return False
        # Check max retries
        if self.restart_count >= MAX_RESTART_ATTEMPTS:
            _log.info(
                f"[Launcher] Plugin service {self.plugin_id} exceeded max restarts ({MAX_RESTART_ATTEMPTS}), giving up."
            )
            return False
        self.restart_count += 1
        _log.info(
            f"[Launcher] Restarting plugin service {self.plugin_id} (attempt {self.restart_count}/{MAX_RESTART_ATTEMPTS})..."
        )
        time.sleep(RESTART_COOLDOWN)
        success = self.start()
        if not success:
            self._circuit_trip("start() returned False")
        else:
            self._circuit_report_success()
        return success

    def get_status(self) -> dict:
        """Return enriched process status information."""
        alive = self.is_alive()
        uptime_seconds = None
        if alive and self.started_at:
            try:
                started = datetime.fromisoformat(self.started_at)
                uptime_seconds = (datetime.now() - started).total_seconds()
            except Exception:
                pass

        # Reconcile `state` with reality: if the process is alive but state
        # says "starting" or "stopped", promote to "running". If process died
        # but state still says "running" (crash detected passively, e.g. by
        # a poll() check here), mark as "error" unless user explicitly stopped.
        if alive:
            if self.state != "running":
                self.state = "running"
        else:
            if self.state == "running":
                # Process died without stop() being called — likely a crash.
                # should_run=true differentiates crash from intentional stop.
                self.state = "error" if self.should_run else "stopped"

        status = {
            "plugin_id": self.plugin_id,
            "display_name": self.display_name or self.plugin_id,
            "plugin_type": self.plugin_type or "",
            "alive": alive,
            "state": self.state,
            "pid": self.process.pid if alive else None,
            "port": self.port,
            "host": self._resolve_host(),
            "auto_start": self._resolve_auto_start(),
            "should_run": self.should_run,
            "restart_count": self.restart_count,
            "max_restarts": self._max_restarts,
            "started_at": self.started_at,
            "uptime_seconds": int(uptime_seconds) if uptime_seconds else None,
            "health_endpoint": self.health_endpoint,
            "health_ok": self._last_health_ok,
            "service_cfg": self.service_cfg,
            # Circuit breaker state
            "circuit_state": self._circuit_state,
            "circuit_fail_count": self._circuit_fail_count,
            "circuit_permanent": self._circuit_permanent,
            "circuit_last_failure_reason": self._circuit_last_failure_reason,
        }
        # ── Plugin-supplied status (P1.4) ──
        try:
            status_path = syscfg.workspace_data_dir("plugins", self.plugin_id, "status.json")
            if os.path.isfile(status_path):
                with open(status_path, encoding="utf-8") as f:
                    extra = json.load(f)
                if isinstance(extra, dict):
                    status["plugin_status"] = extra
        except Exception:
            pass
        return status

    def get_logs(self, lines: int = 200) -> list[str]:
        """Return the last N lines of logs"""
        buf = list(self.log_buffer)
        return buf[-lines:]

    def _forward_logs(self):
        """Forward child process output to console + store in log buffer + persist to file"""
        prefix = f"[svc:{self.plugin_id}]"
        try:
            for line in self.process.stdout:
                line = line.rstrip("\n\r")
                if line:
                    ts = datetime.now().strftime("%H:%M:%S")
                    log_line = f"[{ts}] {line}"
                    self.log_buffer.append(log_line)
                    _log.info(f"{prefix} {line}")
                    # Persist to log file
                    if self._log_file_handle:
                        try:
                            self._log_file_handle.write(log_line + "\n")
                            self._log_file_handle.flush()
                        except Exception:
                            pass
        except (ValueError, OSError):
            pass

    # ── Health check ──

    def _check_health(self) -> bool:
        """Check whether the service is healthy via its /health endpoint."""
        try:
            from opensquad.utils.local_http import open_local

            url = f"http://127.0.0.1:{self.port}{self.health_endpoint}"
            # open_local: see _check_agent_health -- bypass any ambient proxy.
            with open_local(url, timeout=3) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _start_health_monitor(self):
        """Start background health-check thread."""
        self._stop_health.clear()
        if self._health_thread and self._health_thread.is_alive():
            return
        self._health_thread = threading.Thread(
            target=self._health_monitor_loop,
            daemon=True,
            name=f"health-{self.plugin_id}",
        )
        self._health_thread.start()

    def _health_monitor_loop(self):
        """Periodically check process liveness + health endpoint.
        Restarts only when the process dies unexpectedly.
        Health endpoint status is for UI reporting only.
        Circuit breaker resets when the process runs stably."""
        # Initial delay to let the service start up
        self._stop_health.wait(5)
        _stable_since = time.time()
        while not self._stop_health.is_set():
            # Check process liveness
            alive = self.is_alive()
            if not alive and self.should_run:
                _log.info(f"[Launcher] Plugin service {self.plugin_id} process died, attempting restart...")
                self._attempt_auto_restart()
                break

            if alive:
                # Check health endpoint (for UI status only, not restart trigger)
                # Skip for client adapters without a port
                if self.port > 0:
                    self._last_health_ok = self._check_health()
                else:
                    self._last_health_ok = None  # N/A for client adapters

                # Circuit breaker auto-reset: if running stably for CIRCUIT_BREAKER_RESET_SECONDS
                if self._circuit_state != "closed" and (time.time() - _stable_since) >= CIRCUIT_BREAKER_RESET_SECONDS:
                    _log.info(
                        f"[Launcher] Plugin service {self.plugin_id} stable for {CIRCUIT_BREAKER_RESET_SECONDS}s, resetting circuit breaker"
                    )
                    self._circuit_report_success()
                    self.restart_count = 0
                # Update stable timer only when the process first comes up or was previously dead
                if not getattr(self, "_circuit_was_alive", False):
                    _stable_since = time.time()
                self._circuit_was_alive = True
            else:
                self._circuit_was_alive = False

            self._last_health_time = time.time()
            self._stop_health.wait(self.health_check_interval)

    def _attempt_auto_restart(self):
        """Attempt auto-restart with exponential backoff and circuit breaker."""
        if not self.should_run:
            return
        # Check circuit breaker before attempting
        if not self._circuit_allow_retry():
            return
        if self.restart_count >= self._max_restarts:
            _log.info(
                f"[Launcher] Plugin service {self.plugin_id} exceeded max restarts ({self._max_restarts}), giving up."
            )
            self.should_run = False
            self._circuit_trip(f"exceeded {self._max_restarts} restarts", permanent=True)
            return
        self.restart_count += 1
        idx = min(self.restart_count - 1, len(self._restart_backoff) - 1)
        delay = self._restart_backoff[idx]
        _log.info(
            f"[Launcher] Restarting plugin service {self.plugin_id} (attempt {self.restart_count}/{self._max_restarts}) in {delay}s..."
        )
        time.sleep(delay)
        # Stop existing process
        if self.process and self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=5)
            except Exception:
                with contextlib.suppress(Exception):
                    self.process.kill()
        self._close_log_file()
        # Retry
        success = self.start()
        if not success:
            # Check if the failure is permanent (port conflict, missing file, etc.)
            if self._circuit_permanent:
                _log.error(f"[Launcher] Permanent failure for {self.plugin_id}, giving up.")
                self.should_run = False
            else:
                self._circuit_trip("auto-restart start() failed")
        else:
            self._circuit_report_success()

    # ── Log file persistence ──

    def _open_log_file(self):
        """Open log file for persistent storage."""
        try:
            log_dir = syscfg.workspace_data_dir("logs")
            os.makedirs(log_dir, exist_ok=True)
            self._log_file_path = os.path.join(log_dir, f"{self.plugin_id}_service.log")
            self._log_file_handle = open(self._log_file_path, "a", encoding="utf-8")
        except Exception as e:
            _log.warning(f"[Launcher] Warning: Could not open log file for {self.plugin_id}: {e}")

    def _close_log_file(self):
        """Close the log file handle."""
        if self._log_file_handle:
            with contextlib.suppress(Exception):
                self._log_file_handle.close()
            self._log_file_handle = None

    def _record_start_failure(self, reason: str) -> None:
        """Persist a start failure even though no process was spawned.

        The log file used to be opened only right before ``Popen()``, so a
        service that failed dependency checks left no ``<id>_service.log`` at
        all — indistinguishable from "the launcher ignored me".
        """
        self._open_log_file()
        if not self._log_file_handle:
            return
        try:
            stamp = datetime.now().isoformat(timespec="seconds")
            self._log_file_handle.write(f"[{stamp}] [launcher] start failed: {reason}\n")
            self._log_file_handle.flush()
        except Exception as e:  # noqa: BLE001 - diagnostics must never break start()
            _log.warning(f"[Launcher] Could not write start-failure log for {self.plugin_id}: {e}")
        finally:
            self._close_log_file()


def _resolve_discovery_port(info: dict) -> int:
    """Resolve port for a discovered but not-yet-registered service."""
    plugin_id = info.get("plugin_id", "")
    service_cfg = info.get("service_cfg", {})

    # 1. data/plugins/{id}/config.json → port
    config_path = syscfg.workspace_data_dir("plugins", plugin_id, "config.json")
    if os.path.isfile(config_path):
        try:
            cfg = _read_json(config_path)
            if "port" in cfg:
                return int(cfg["port"])
        except Exception:
            pass

    # 2. system_config.json ports.{port_key}
    port_key = service_cfg.get("port_key", "")
    if port_key:
        try:
            return syscfg.port(port_key)
        except Exception:
            pass

    # 3. plugin.json service.default_port — if unset, service has no port (client adapter)
    return service_cfg.get("default_port", 0)


def _resolve_uv_executable() -> str | None:
    """Detect the ``uv`` binary on PATH.

    ``uv`` is a Rust-based pip replacement that is 10-100x faster and,
    crucially, does NOT require pip to be bootstrapped in the target
    Python — ``uv pip install --python <target>`` writes directly into
    the target's site-packages. This sidesteps the entire ensurepip /
    get-pip.py fallback chain that embed Python forces us into.
    """
    return shutil.which("uv")


def _normalize_pip_pkg(dep: str) -> str:
    """Strip extras/version pins from a requirements-style dep string."""
    return dep.split("[")[0].split("==")[0].split(">=")[0].split("<=")[0].split("~=")[0].strip()


def _pip_deps_need_light_batch(pip_deps: list) -> bool:
    """True if any declared dep is a light package covered by the batch install."""
    for dep in pip_deps or []:
        pkg = _normalize_pip_pkg(str(dep))
        if pkg and pkg not in _HEAVY_PACKAGES:
            return True
    return False


def _schedule_playwright_browser_download() -> None:
    """Kick off Chromium download in the background — never block service start."""
    if getattr(_schedule_playwright_browser_download, "_started", False):
        return
    _schedule_playwright_browser_download._started = True  # type: ignore[attr-defined]
    threading.Thread(
        target=_ensure_playwright_browser,
        daemon=True,
        name="playwright-chromium-download",
    ).start()
    _log.info("[Launcher] Playwright Chromium download scheduled in background")


def _ensure_pip_and_install(packages: list, label: str = "") -> bool:
    """Install pip packages, bootstrapping pip itself if needed. Returns True on success.

    Targets the *plugin service Python* (``_plugin_python_executable()``), NOT
    ``sys.executable``. In a PyInstaller bundle ``sys.executable`` is the frozen
    ``run.exe`` and pip would install into the read-only ``_internal/`` tree
    (or silently no-op because importlib already sees the bundled copies).
    Plugin services are spawned with the Agent Python runtime, so dependencies
    must land in *that* interpreter's site-packages.

    Concurrent callers (parallel plugin auto-start) are serialized via
    ``_pip_install_lock`` so uv/pip do not race on the same environment.
    """
    if not packages:
        return True

    with _pip_install_lock:
        ok = _ensure_pip_and_install_unlocked(packages, label=label)
    if ok:
        # The dist → import-name snapshot was taken before these packages
        # existed; re-read it so verification resolves them from metadata
        # instead of guessing dash-to-underscore.
        _invalidate_plugin_dist_module_map()
    return ok


def _ensure_pip_and_install_unlocked(packages: list, label: str = "") -> bool:
    """Inner install implementation — caller must hold ``_pip_install_lock``."""
    label_prefix = f"[{label}] " if label else ""
    target_python = _plugin_python_executable()

    reason = _plugin_python_failure_reason()
    if reason:
        _log.error(f"[Launcher] {label_prefix}Refusing pip install: {reason}")
        return False

    # If the target Python differs from sys.executable (frozen-bundle mode),
    # log it so the operator can see where deps are going.
    if os.path.normcase(target_python) != os.path.normcase(sys.executable):
        _log.info(f"[Launcher] {label_prefix}Installing to plugin Python: {target_python}")

    # Build the clean env once — used by both uv and pip paths below.
    # Sanitizes PYTHONHOME/PYTHONPATH so the launcher's frozen-bundle env
    # does not leak into the Agent Python embed.
    clean_env = _build_child_process_env(python_exe=target_python)

    # ── Prefer uv when available ──────────────────────────────────────────
    # uv doesn't need pip to be bootstrapped in the target Python, so it
    # skips the entire ensurepip / get-pip.py fallback chain (the source
    # of beta.2's "circuit breaker permanently open" bug on embed Python).
    # If uv fails for any reason, fall through to the pip path below.
    uv_exe = _resolve_uv_executable()
    if uv_exe:
        _log.info(f"[Launcher] {label_prefix}Using uv to install {len(packages)} package(s) into {target_python}")
        try:
            r = subprocess.run(
                [uv_exe, "pip", "install", "--python", target_python, *packages],
                capture_output=True,
                check=False,
                timeout=180,
                env=clean_env,
            )
            if r.returncode == 0:
                _log.info(f"[Launcher] {label_prefix}uv install succeeded")
                return True
            stderr = to_text(r.stderr, encoding="utf-8").strip() if r.stderr else ""
            _log.warning(
                f"[Launcher] {label_prefix}uv pip install failed (exit {r.returncode}): {stderr} — falling back to pip"
            )
        except subprocess.TimeoutExpired:
            _log.warning(f"[Launcher] {label_prefix}uv pip install timed out (180s) — falling back to pip")
        except Exception as e:
            _log.warning(f"[Launcher] {label_prefix}uv pip install exception: {e} — falling back to pip")
        # Fall through to pip path

    # Check if pip is available; if not, bootstrap it.
    # Use _build_child_process_env() (same as PluginServiceProcess.start())
    # to sanitize PYTHONHOME/PYTHONPATH — without this the launcher's
    # frozen-bundle env can leak into the Agent Python embed and cause
    # pip detection to fail even though pip is installed.
    pip_available = False
    try:
        r = subprocess.run(
            [target_python, "-m", "pip", "--version"],
            capture_output=True,
            check=False,
            timeout=15,
            env=clean_env,
        )
        pip_available = r.returncode == 0
        if not pip_available:
            stderr = to_text(r.stderr, encoding="utf-8")[:200] if r.stderr else ""
            _log.info(f"[Launcher] {label_prefix}pip --version exit={r.returncode}, stderr={stderr!r}")
    except subprocess.TimeoutExpired:
        _log.warning(f"[Launcher] {label_prefix}pip --version timed out (15s)")
        pip_available = False
    except Exception as e:
        _log.warning(f"[Launcher] {label_prefix}pip --version exception: {e}")
        pip_available = False

    if not pip_available:
        _log.info(f"[Launcher] {label_prefix}pip not found, bootstrapping via ensurepip...")
        try:
            # ensurepip on embed Python (no ensurepip module) hangs — use
            # short timeout so we fail fast and fall back to get-pip.py.
            r = subprocess.run(
                [target_python, "-m", "ensurepip", "--default-pip"],
                capture_output=True,
                check=False,
                timeout=15,
                env=clean_env,
            )
            if r.returncode != 0:
                _log.info(
                    f"[Launcher] {label_prefix}ensurepip failed (exit {r.returncode}), trying get-pip.py fallback..."
                )
                # Fallback: download and run get-pip.py
                import tempfile
                import urllib.request

                get_pip_url = "https://bootstrap.pypa.io/get-pip.py"
                with tempfile.NamedTemporaryFile(suffix=".py", delete=False, mode="w") as tmp:
                    tmp_path = tmp.name
                try:
                    urllib.request.urlretrieve(get_pip_url, tmp_path)
                    r2 = subprocess.run(
                        [target_python, tmp_path],
                        capture_output=True,
                        check=False,
                        timeout=120,
                        env=clean_env,
                    )
                    if r2.returncode != 0:
                        stderr2 = to_text(r2.stderr, encoding="utf-8")[:200] if r2.stderr else ""
                        _log.info(f"[Launcher] {label_prefix}get-pip.py also failed (exit {r2.returncode}): {stderr2}")
                        return False
                finally:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_path)
            # Verify pip works now
            r3 = subprocess.run(
                [target_python, "-m", "pip", "--version"],
                capture_output=True,
                check=False,
                timeout=15,
                env=clean_env,
            )
            if r3.returncode != 0:
                _log.info(f"[Launcher] {label_prefix}pip still not available after bootstrapping")
                return False
            _log.info(f"[Launcher] {label_prefix}pip bootstrapped successfully")
        except subprocess.TimeoutExpired:
            _log.warning(
                f"[Launcher] {label_prefix}ensurepip timed out (15s) — embed Python likely has no ensurepip module"
            )
            # Last resort: try get-pip.py directly
            try:
                import tempfile
                import urllib.request

                get_pip_url = "https://bootstrap.pypa.io/get-pip.py"
                with tempfile.NamedTemporaryFile(suffix=".py", delete=False, mode="w") as tmp:
                    tmp_path = tmp.name
                try:
                    urllib.request.urlretrieve(get_pip_url, tmp_path)
                    r2 = subprocess.run(
                        [target_python, tmp_path],
                        capture_output=True,
                        check=False,
                        timeout=120,
                        env=clean_env,
                    )
                    if r2.returncode != 0:
                        _log.info(
                            f"[Launcher] {label_prefix}get-pip.py failed after ensurepip timeout (exit {r2.returncode})"
                        )
                        return False
                finally:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_path)
            except Exception as e2:
                _log.info(f"[Launcher] {label_prefix}get-pip.py fallback also failed: {e2}")
                return False
        except Exception as e:
            _log.info(f"[Launcher] {label_prefix}Failed to bootstrap pip: {e}")
            return False

    try:
        r = subprocess.run(
            [target_python, "-m", "pip", "install", "--quiet", *packages],
            capture_output=True,
            check=False,
            timeout=300,
            env=clean_env,
        )
        if r.returncode != 0:
            stderr = to_text(r.stderr, encoding="utf-8").strip() if r.stderr else ""
            _log.info(f"[Launcher] {label_prefix}pip install failed (exit {r.returncode}): {stderr}")
            return False
        return True
    except Exception as e:
        _log.info(f"[Launcher] {label_prefix}pip install failed: {e}")
        return False


# ── Plugin dependency probing ───────────────────────────────────────────────
# A probe spawns the plugin interpreter and imports one module. Cold imports of
# real plugin deps are not instant (measured on the bundled Agent Python:
# lark_oapi ~10s, torch ~4s, transformers ~2.4s) and the box is usually busy
# while the launcher starts a dozen services, so the budget has to be generous:
# a probe that merely ran out of time must never be read as "dependency is not
# installed" — that is what used to open the circuit breaker and refuse to start
# perfectly healthy services.
_PLUGIN_MODULE_PROBE_TIMEOUT_S = 60.0

# Modules verified present. Only positives are cached: a positive cannot become
# a negative without an uninstall, and caching them removes the repeated cold
# import cost (deps are probed per service *and* in the startup batch).
_plugin_module_present: set[str] = set()
_plugin_module_lock = threading.Lock()

# {normalized interpreter path: {normalized distribution name: [module names]}}
_plugin_dist_module_map_cache: dict[str, dict[str, list[str]]] = {}

# Read ``{dist: [top-level module, ...]}`` from the interpreter's own metadata.
_METADATA_PROBE_SRC = (
    "import importlib.metadata as m, json\n"
    "rev = {}\n"
    "for mod, dists in m.packages_distributions().items():\n"
    "    for dist in dists:\n"
    "        rev.setdefault(dist.lower().replace('_', '-'), []).append(mod)\n"
    "print(json.dumps(rev))\n"
)


def _normalize_dist_name(name: str) -> str:
    """PEP 503-ish normalization so ``python-telegram-bot`` == ``Python_Telegram_Bot``."""
    return name.strip().lower().replace("_", "-")


def _plugin_dist_module_map(target_python: str) -> dict[str, list[str]]:
    """``{distribution: [import names]}`` per the *plugin* interpreter's metadata.

    A hand-maintained name map rots: ``python-telegram-bot`` imports as
    ``telegram``, and the launcher spent every startup reinstalling it and then
    reporting it missing.  ``importlib.metadata`` knows the real answer for the
    packages that are installed, so ask the interpreter that runs the plugins.

    Empty when metadata is unavailable (source .venv, exotic runtimes) — callers
    fall back to the static map and the dash-to-underscore guess.
    """
    key = os.path.normcase(os.path.abspath(target_python))
    cached = _plugin_dist_module_map_cache.get(key)
    if cached is not None:
        return cached

    snapshot: dict[str, list[str]] = {}
    try:
        r = subprocess.run(
            [target_python, "-c", _METADATA_PROBE_SRC],
            capture_output=True,
            check=False,
            timeout=_PLUGIN_MODULE_PROBE_TIMEOUT_S,
            env=_build_child_process_env(python_exe=target_python),
        )
        if r.returncode == 0 and r.stdout:
            loaded = json.loads(to_text(r.stdout, encoding="utf-8"))
            if isinstance(loaded, dict):
                snapshot = {str(k): [str(m) for m in v] for k, v in loaded.items() if isinstance(v, list)}
    except Exception as e:  # noqa: BLE001
        _log.debug(f"[Launcher] distribution metadata probe failed for {target_python}: {e}")

    _plugin_dist_module_map_cache[key] = snapshot
    return snapshot


def _invalidate_plugin_dist_module_map() -> None:
    """Drop the metadata snapshot so a fresh install resolves its import names."""
    _plugin_dist_module_map_cache.clear()


def _resolve_import_candidates(dep: str) -> list[str]:
    """Import names to try for a declared pip dependency, most likely first.

    Order: explicit map entry → real metadata for the installed distribution →
    ``dash → underscore`` guess.  The map stays first because it is the only
    source that can name the import of a distribution that is *not installed
    yet* (the guess is wrong for e.g. ``pillow``/``PIL``, but the post-install
    re-check resolves it from metadata).
    """
    pkg = _normalize_pip_pkg(dep)
    candidates: list[str] = []

    mapped = _pkg_import_map().get(pkg)
    if mapped:
        candidates.append(mapped)

    modules = _plugin_dist_module_map(_plugin_python_executable()).get(_normalize_dist_name(pkg), [])
    # Prefer public names: pyyaml reports both ``_yaml`` and ``yaml``.
    candidates.extend(sorted(modules, key=lambda n: (n.startswith("_"), n)))

    candidates.append(pkg.replace("-", "_"))

    seen: set[str] = set()
    return [c for c in candidates if c and not (c in seen or seen.add(c))]


def _plugin_python_import_status(import_name: str) -> str:
    """``"present"`` / ``"missing"`` / ``"unknown"`` for one import name.

    Runs the import in a subprocess rather than in-process: the launcher may be
    a frozen ``run.exe`` carrying its own bundled fastapi/uvicorn/click, so an
    in-process import would succeed even when the plugin runtime lacks them.

    ``"unknown"`` means the probe could not decide within the timeout.  Treat it
    as *not* a missing dependency — see _PLUGIN_MODULE_PROBE_TIMEOUT_S.
    """
    with _plugin_module_lock:
        if import_name in _plugin_module_present:
            return "present"

    target_python = _plugin_python_executable()
    try:
        r = subprocess.run(
            [target_python, "-c", f"import {import_name}"],
            capture_output=True,
            check=False,
            timeout=_PLUGIN_MODULE_PROBE_TIMEOUT_S,
            # Clean env for a foreign interpreter: the launcher's PYTHONPATH
            # entries belong to the launcher's own Python.
            env=_build_child_process_env(python_exe=target_python),
        )
    except subprocess.TimeoutExpired:
        _log.warning(
            f"[Launcher] _plugin_python_has_module('{import_name}') -> inconclusive "
            f"(no answer in {_PLUGIN_MODULE_PROBE_TIMEOUT_S:.0f}s)"
        )
        return "unknown"
    except Exception as e:  # noqa: BLE001
        _log.warning(f"[Launcher] _plugin_python_has_module('{import_name}') -> exception: {e}")
        return "unknown"

    if r.returncode == 0:
        with _plugin_module_lock:
            _plugin_module_present.add(import_name)
        return "present"

    stderr = to_text(r.stderr, encoding="utf-8")[:200] if r.stderr else ""
    _log.debug(
        f"[Launcher] _plugin_python_has_module('{import_name}') -> False (exit={r.returncode}, stderr={stderr!r})"
    )
    return "missing"


def _plugin_python_dist_status(dep: str) -> str:
    """:func:`_plugin_python_import_status` for a pip dependency name.

    ``present`` if the distribution is installed or any candidate import works;
    else ``unknown`` when every candidate that could have worked was
    inconclusive, else ``missing``.
    """
    target_python = _plugin_python_executable()

    # Fast path — installed is answered by importlib.metadata, not by importing.
    # The metadata table costs one cached subprocess for the whole startup batch,
    # while an import probe spawns the interpreter once per dependency: a cold
    # `import lark_oapi` alone measures 10-13s, and under startup load it blew
    # the 60s budget, holding `_plugin_deps_ready` for 66s and blocking *every*
    # service — for a dependency only a disabled plugin declared. Keep the
    # import probe for the not-installed case (it still succeeds for a dev
    # checkout importing from source).
    if _normalize_dist_name(_normalize_pip_pkg(dep)) in _plugin_dist_module_map(target_python):
        return "present"

    saw_unknown = False
    for name in _resolve_import_candidates(dep):
        status = _plugin_python_import_status(name)
        if status == "present":
            return "present"
        if status == "unknown":
            saw_unknown = True
    return "unknown" if saw_unknown else "missing"


def _classify_plugin_deps(deps: list[str]) -> tuple[list[str], list[str]]:
    """Split declared pip deps into ``(missing, inconclusive)``.

    A dependency whose probe timed out is *inconclusive*, not missing.  Callers
    install both, but only ``missing`` justifies refusing to start a service.
    """
    missing: list[str] = []
    inconclusive: list[str] = []
    for dep in deps:
        status = _plugin_python_dist_status(dep)
        if status == "unknown":
            inconclusive.append(dep)
        elif status == "missing":
            missing.append(dep)
    return missing, inconclusive


def _plugin_python_has_module(import_name: str) -> bool:
    """True when ``import_name`` imports cleanly in the plugin service Python.

    Thin boolean wrapper over :func:`_plugin_python_import_status`; callers that
    gate a service start on the answer should use the tri-state version so an
    inconclusive probe is not mistaken for a missing dependency.
    """
    return _plugin_python_import_status(import_name) == "present"


def _ensure_playwright_browser() -> bool:
    """Download Chromium for Playwright if not already present.

    ``pip install playwright`` only installs the Python binding. The browser
    binary must be downloaded separately via ``playwright install chromium``.
    This is a ~150MB download, so we skip it in the batch install and only
    run it when a plugin that depends on playwright is actually started.

    Check the executable for this specific interpreter and Playwright revision.

    **Frozen-mode fix**: When no system Python 3.11 is available, plugin
    services fall back to running on the frozen ``run.exe``, which uses the
    bundled playwright (e.g. 1.61.1-beta needing chromium-1228).  The old
    code ran ``run.exe -m playwright install chromium``, but run.exe's entry
    point does not support ``-m`` — it starts the gateway instead, so
    chromium was never installed.  Now we detect frozen mode and use
    ``run.exe --service playwright-install chromium`` which invokes the
    bundled playwright's Node driver directly, ensuring the browser
    revision matches the bundled playwright version.
    """
    target_python = _plugin_python_executable()
    # Detect frozen mode: if target_python is sys.executable (run.exe), we
    # must use --service playwright-install instead of -m playwright.
    is_frozen_exe = getattr(sys, "frozen", False) and os.path.abspath(target_python) == os.path.abspath(sys.executable)

    # A timestamp can outlive a browser cache or an interpreter upgrade.
    # Never attempt a download on a driver, permission or environment error.
    try:
        if is_frozen_exe:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                installed = os.path.isfile(pw.chromium.executable_path)
        else:
            result = subprocess.run(
                [
                    target_python,
                    "-c",
                    "import os, sys\nfrom playwright.sync_api import sync_playwright\n"
                    "with sync_playwright() as pw:\n"
                    "    sys.exit(0 if os.path.isfile(pw.chromium.executable_path) else 42)",
                ],
                capture_output=True,
                timeout=15,
                env=_build_child_process_env(python_exe=target_python),
            )
            if result.returncode not in (0, 42):
                _log.warning("[Launcher] Cannot check Playwright (exit %d). Run opensquad doctor.", result.returncode)
                return False
            installed = result.returncode == 0
        if installed:
            return True
    except Exception as exc:
        _log.warning("[Launcher] Cannot check Chromium (%s). Run opensquad doctor.", type(exc).__name__)
        return False

    if is_frozen_exe:
        cmd = [target_python, "--service", "playwright-install", "chromium"]
        _log.info("[Launcher] Downloading Playwright Chromium (frozen mode, ~150MB)...")
    else:
        cmd = [target_python, "-m", "playwright", "install", "chromium"]
        _log.info("[Launcher] Downloading Playwright Chromium (system Python, ~150MB)...")

    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            timeout=300,
            env=_build_child_process_env(python_exe=target_python),
        )
        if r.returncode == 0:
            _log.info("[Launcher] Playwright Chromium downloaded successfully")
            return True
        stderr = to_text(r.stderr, encoding="utf-8")[:500] if r.stderr else ""
        stdout = to_text(r.stdout, encoding="utf-8")[:500] if r.stdout else ""
        _log.error(f"[Launcher] Playwright browser install failed (exit {r.returncode}): {stderr or stdout}")
        return False
    except subprocess.TimeoutExpired:
        _log.error("[Launcher] Playwright browser install timed out (300s)")
        return False
    except Exception as e:
        _log.error(f"[Launcher] Playwright browser install exception: {e}")
        return False


def _install_builtin_plugin_deps(svc_infos: list[dict]):
    """Install all built-in plugin pip dependencies in one batch at startup.

    Scans all discovered plugin services, collects their dependencies.pip entries,
    deduplicates, checks which are already installed, and installs missing ones.

    This is the primary install path for built-in plugins.
    Per-service _install_dependencies() in PluginServiceProcess serves as a
    safety net for hot-installed plugins (installed while launcher is running).

    Signals ``_plugin_deps_ready`` when done (success or failure) so that
    ``PluginServiceProcess.start()`` can stop waiting and proceed.
    """
    try:
        reason = _plugin_python_failure_reason()
        if reason:
            # Probing/installing through the bundle binary would spawn gateway
            # processes for every dependency. Report once and let the per-plugin
            # start path surface the reason on the service card.
            _log.error("[Launcher] Skipping plugin dependency bootstrap: %s", reason)
            return

        all_deps: set = set()
        skipped: list[str] = []
        for info in svc_infos:
            plugin_id = info.get("plugin_id", "")
            # Only pre-install for services that will actually boot. Deps of a
            # disabled service are installed on demand by
            # PluginServiceProcess._install_dependencies() when the user starts
            # it; pre-checking them here held the whole batch (and therefore
            # every other service's start, via `_plugin_deps_ready`) hostage to
            # a dependency nothing was going to use — a disabled feishu alone
            # cost 66s of startup because of `lark_oapi`.
            if not info.get("plugin_enabled", True) or not resolve_auto_start(plugin_id, info.get("service_cfg") or {}):
                skipped.append(plugin_id)
                continue
            for d in info.get("dependencies", {}).get("pip", []) or []:
                all_deps.add(d)

        if skipped:
            _log.info(f"[Launcher] Not pre-installing dependencies for disabled service(s): {skipped}")

        if not all_deps:
            _plugin_deps_ready.set()
            return

        # Heavy packages that pull in huge transitive deps (torch ~2GB for
        # whisper, etc.). These are skipped in the batch install so they don't
        # block ALL service starts — the per-service _install_dependencies()
        # safety net handles them when the specific service is actually started.
        # Without this, `pip install openai-whisper` (which pulls torch) can take
        # 10+ minutes and every PluginServiceProcess.start() waits on
        # _plugin_deps_ready, making websearch/external_api unstartable.
        missing = []
        skipped_heavy = []
        to_check = []
        for dep in sorted(all_deps):
            if _normalize_pip_pkg(dep) in _HEAVY_PACKAGES:
                skipped_heavy.append(dep)
            else:
                to_check.append(dep)

        missing, inconclusive = _classify_plugin_deps(to_check)
        if inconclusive:
            # Install anyway (a no-op when already present) but never report it
            # as a missing dependency.
            _log.info(f"[Launcher] Dependency probe inconclusive, installing to be safe: {inconclusive}")
            missing.extend(inconclusive)

        if skipped_heavy:
            _log.info(
                f"[Launcher] Skipping heavy packages in batch install (will install per-service on start): {skipped_heavy}"
            )

        if missing:
            _log.info(f"[Launcher] Installing built-in plugin dependencies ({len(missing)} package(s)): {missing}")
            if _ensure_pip_and_install(missing, label="builtin"):
                _log.info("[Launcher] All plugin dependencies installed.")
            else:
                _log.warning("[Launcher] Warning: Batch dependency install failed.")
        else:
            _log.info(f"[Launcher] All built-in plugin dependencies already installed ({len(all_deps)} packages).")
    finally:
        # Always signal — even on failure — so PluginServiceProcess.start()
        # doesn't block forever. Per-service _install_dependencies() will do
        # a retry and report the actual missing deps.
        _plugin_deps_ready.set()
