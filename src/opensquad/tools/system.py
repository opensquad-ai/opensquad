"""
System Tools v2.1
Provides system information, control functions, and a powerful background job management system.
Allows agents to execute time-consuming commands in a "non-blocking" manner and poll for results.
"""

import asyncio
import contextvars
import os
import platform
import queue
import re
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from typing import Any

import psutil

try:
    from ..sleep_controller import sleep_controller
    from ..tool import logger
except ImportError:
    import logging

    logger = logging.getLogger(__name__)
    sleep_controller = None

import contextlib

# Process-lifetime state (ContextVar token store, job/shell registries, locks).
# It lives in a leaf module ON PURPOSE: boot hot-reload does
# ``importlib.reload(opensquad.tools.system)``, which rebinds every module-level
# name here. A rebound ``ContextVar`` invalidated the tokens handed to
# ``_runner/_turn_loop.py`` (``ValueError: ... was created by a different
# ContextVar`` -> "Task failed"), and rebound containers silently orphaned every
# running job / shell. See ``_system_state`` for the full story.
from opensquad.tools._system_state import (
    _ACTIVE_TOOL_CTX_STACK,
    _ACTIVE_TOOL_LOCK,
    _JOB_UI_META,
    _JOB_UI_META_LOCK,
    _JOBS,
    _SESSIONS,
    _tool_call_ctx,
)
from opensquad.utils.bundle_env import sanitize_library_path
from opensquad.utils.path_utils import get_workspace_root as _get_workspace_root
from opensquad.utils.path_utils import is_path_safe as _is_path_safe

# Project root (workspace-aware)
_PROJECT_ROOT = _get_workspace_root()

# Models often append `| more` / `| less`, which hangs a persistent shell
# waiting for interactive pager input until the user hits Stop.
_INTERACTIVE_PAGER_RE = re.compile(
    r"[ \t]*\|[ \t]*(?:more|less|most|pg)(?:\.com)?(?:[ \t]+[^\n|&]*)?[ \t]*$",
    re.IGNORECASE,
)
# `git diff` / `git log` use a pager when they think stdout is a console
# (Windows hidden cmd still counts). The pager never sees a keypress, so
# the command hangs until timeout and every later run_session_job is stuck.
_GIT_INVOKE_RE = re.compile(
    r"(^|[;&|\n]\s*)(git)(\.exe)?(\s+)(?!--no-pager\b)",
    re.IGNORECASE,
)


def _strip_interactive_pager(command: str) -> str:
    cmd = (command or "").rstrip()
    new, n = _INTERACTIVE_PAGER_RE.subn("", cmd)
    stripped = new.strip()
    if n and stripped:
        logger.warning("[system] stripped interactive pager: %r -> %r", command, stripped)
        return stripped
    return cmd


def _inject_git_no_pager(command: str) -> str:
    cmd = command or ""
    new, n = _GIT_INVOKE_RE.subn(r"\1\2\3\4--no-pager ", cmd)
    if n:
        logger.debug("[system] injected git --no-pager: %r -> %r", command, new)
    return new


def _prepare_shell_command(command: str) -> str:
    return _inject_git_no_pager(_strip_interactive_pager(command))


def _sandbox_check(command: str) -> str | None:
    """Weak-sandbox gate for agent-driven shell commands (M0).

    Returns a rejection message when the command is blocked by policy, else
    None. Import is lazy so the tools layer never hard-depends on the
    security package at import time.
    """
    try:
        from opensquad.security.sandbox import check_shell_command

        return check_shell_command(command)
    except Exception:
        logger.debug("[system] sandbox check unavailable", exc_info=True)
        return None


def _noninteractive_shell_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Env for agent-driven shells: no git/less pagers, no interactive git prompts."""
    env = dict(base) if base is not None else os.environ.copy()
    # A frozen agent inherits the bundle dir on LD_LIBRARY_PATH; leaving it in
    # place makes curl/pacman fail with "version 'OPENSSL_3.2.0' not found".
    sanitize_library_path(env)
    env["PYTHONUNBUFFERED"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = env.get("GIT_ASKPASS") or ""
    # Empty GIT_PAGER is not enough on every Git build; `cat` is ignored when
    # missing from PATH, but --no-pager on the command line still wins.
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["LESS"] = "FRX"
    if not env.get("TERM"):
        env["TERM"] = "dumb"
    if os.name == "nt":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def _resolve_working_directory(working_directory: str | None) -> str:
    """
    Resolve working directory relative to workspace root.
    - None/empty -> workspace root
    - relative path -> workspace_root / relative_path
    - absolute path -> as-is
    """
    root = _get_workspace_root()
    if not working_directory:
        return root
    if os.path.isabs(working_directory):
        return os.path.normcase(os.path.abspath(working_directory))
    return os.path.normcase(os.path.abspath(os.path.join(root, working_directory)))


# _is_path_safe is imported from opensquad.utils.path_utils above

# --- Tool-call UI context (set by runner / tool_turn_executor around registry.call) ---
# Backed by ``_system_state`` — imported at the top so a module reload rebinds
# these names to the same objects instead of fresh, empty ones.


def set_tool_call_context(*, sid: str = "", call_id: str = "", tool_name: str = "") -> contextvars.Token:
    """Bind current tool invocation so Jobs/ShellSessions can stream to the web UI."""
    payload = {"sid": sid or "", "call_id": call_id or "", "tool_name": tool_name or ""}
    with _ACTIVE_TOOL_LOCK:
        _ACTIVE_TOOL_CTX_STACK.append(payload)
    return _tool_call_ctx.set(payload)


def reset_tool_call_context(token: contextvars.Token) -> None:
    with _ACTIVE_TOOL_LOCK:
        if _ACTIVE_TOOL_CTX_STACK:
            _ACTIVE_TOOL_CTX_STACK.pop()
    _tool_call_ctx.reset(token)


def get_tool_call_context() -> dict[str, str]:
    ctx = _tool_call_ctx.get()
    if ctx and ctx.get("call_id"):
        return dict(ctx)
    with _ACTIVE_TOOL_LOCK:
        if _ACTIVE_TOOL_CTX_STACK:
            return dict(_ACTIVE_TOOL_CTX_STACK[-1])
    return dict(ctx or {})


def emit_job_event(etype: str, payload: dict[str, Any]) -> None:
    """Thread-safe EventBus emit for job_stdout / job_status (GatewayAdapter forwards)."""
    try:
        from opensquad import bus

        sid = str(payload.get("sid") or "")
        bus.emit(etype, {"sid": sid, "data": payload})
    except Exception:
        logger.debug("[system] emit_job_event(%s) failed", etype, exc_info=True)


def _register_job_ui_meta(job_id: str, *, call_id: str, sid: str, command: str) -> None:
    with _JOB_UI_META_LOCK:
        _JOB_UI_META[job_id] = {"call_id": call_id, "sid": sid, "command": command}


def _pop_job_ui_meta(job_id: str) -> dict[str, str]:
    with _JOB_UI_META_LOCK:
        return dict(_JOB_UI_META.pop(job_id, {}) or {})


def _peek_job_ui_meta(job_id: str) -> dict[str, str]:
    with _JOB_UI_META_LOCK:
        return dict(_JOB_UI_META.get(job_id) or {})


def _emit_job_stdout_chunk(
    *,
    call_id: str,
    sid: str,
    job_id: str,
    command: str,
    chunk: str,
) -> None:
    if not call_id or not chunk:
        return
    emit_job_event(
        "job_stdout",
        {
            "sid": sid,
            "call_id": call_id,
            "job_id": job_id,
            "command": command,
            "chunk": chunk,
        },
    )


# --- Background job management core ---


class Job:
    def __init__(self, job_id: str, command: str, shell: bool = True, working_directory: str | None = None):
        self.id = job_id
        self.command = command
        self.process: subprocess.Popen | None = None
        self.stdout_queue: queue.Queue[str] = queue.Queue()
        self.output_log: list[str] = []
        self._log_lock = threading.Lock()
        self.start_time = None
        self.end_time = None
        self.return_code = None
        self.shell = shell
        self.working_directory = _resolve_working_directory(working_directory)
        ctx = get_tool_call_context()
        self.ui_call_id = ctx.get("call_id", "")
        self.ui_sid = ctx.get("sid", "")
        # Session changeset: capture shell/CMD file mutations via git porcelain
        self._shell_watch_root: str | None = None
        self._shell_watch_done = False
        # Whether the finished job should hand its result to the agent. A
        # blocking ``start_job`` already returns the result as its tool
        # result, so pushing it again would duplicate the work; a
        # non-blocking one does not wait, so nobody else would ever tell the
        # agent that it finished.
        self.notify_agent = True
        # One completion notification per job, however many paths notice it.
        self._notified = False

    def start(self):
        self.start_time = datetime.now()
        try:
            # Subprocess environment: force Python subprocesses to output UTF-8
            env = _noninteractive_shell_env()

            # Start process with redirected output
            # Windows: create a new process group so Ctrl+C / console shutdown
            # signals from the launcher are less likely to cascade into this job.
            creationflags = 0
            if platform.system() == "Windows":
                # CREATE_NEW_PROCESS_GROUP: isolate from parent's Ctrl+C group.
                # Avoid CREATE_NO_WINDOW — it can raise Windows 0xc0000142 dialogs
                # when spawning console python.exe (use SW_HIDE via startupinfo).
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE
            else:
                startupinfo = None

            self.process = subprocess.Popen(
                self.command,
                # Security: shell=True allows pipes/redirects/chaining ("&&", "|").
                # The agent is a trusted entity within the OpenSquad sandbox;
                # agent configuration and role cards constrain what commands
                # the model can request.  If stricter isolation is needed,
                # set shell=False and implement an allow-list of safe commands
                # in the agent's role card / tool definitions.
                # B602 suppressed below: rationale is the comment block above.
                shell=self.shell,  # nosec B602
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,  # Merge stderr into stdout
                stdin=subprocess.DEVNULL,
                bufsize=0,  # Unbuffered for real-time reading
                text=False,  # Binary read to prevent encoding crashes
                env=env,
                cwd=self.working_directory,
                creationflags=creationflags,
                startupinfo=startupinfo,
            )

            # Start listener thread
            t = threading.Thread(target=self._read_output, daemon=True)
            t.start()
            return True, "Started"
        except Exception as e:
            self.end_time = datetime.now()
            return False, str(e)

    def _ui_ids(self) -> tuple[str, str]:
        """Resolve call_id/sid — prefer instance fields, fall back to job meta table."""
        if self.ui_call_id:
            return self.ui_call_id, self.ui_sid
        meta = _peek_job_ui_meta(self.id)
        call_id = meta.get("call_id", "") or self.ui_call_id
        sid = meta.get("sid", "") or self.ui_sid
        if call_id and not self.ui_call_id:
            self.ui_call_id = call_id
            self.ui_sid = sid
        return call_id, sid

    def _emit_line(self, decoded: str) -> None:
        self.stdout_queue.put(decoded)
        with self._log_lock:
            self.output_log.append(decoded)
            line_count = len(self.output_log)
        call_id, sid = self._ui_ids()
        if call_id:
            _emit_job_stdout_chunk(
                call_id=call_id,
                sid=sid,
                job_id=self.id,
                command=self.command,
                chunk=decoded + "\n",
            )
            self._ui_emitted_lines = max(getattr(self, "_ui_emitted_lines", 0), line_count)
        else:
            logger.debug("[system] job %s stdout dropped (no call_id): %r", self.id, decoded[:80])

    def emit_ui_catchup(self) -> None:
        """Emit any log lines not yet pushed to the web UI (safe to call from check_job / wait loops)."""
        call_id, sid = self._ui_ids()
        if not call_id:
            return
        with self._log_lock:
            lines = list(self.output_log)
        already = getattr(self, "_ui_emitted_lines", 0)
        if len(lines) <= already:
            return
        new_lines = lines[already:]
        self._ui_emitted_lines = len(lines)
        chunk = "\n".join(new_lines) + "\n"
        _emit_job_stdout_chunk(
            call_id=call_id,
            sid=sid,
            job_id=self.id,
            command=self.command,
            chunk=chunk,
        )

    def _read_output(self):
        """Background thread: read output stream in real-time."""
        if not self.process or not self.process.stdout:
            return

        # Use read()+split rather than readline-only so partially flushed chunks
        # still surface promptly on Windows pipes.
        pending = b""
        while True:
            try:
                chunk = self.process.stdout.read(4096)
            except Exception:
                break
            if not chunk:
                break
            pending += chunk
            while b"\n" in pending or b"\r" in pending:
                # Prefer \n; also handle \r\n / bare \r
                if b"\r\n" in pending:
                    line, pending = pending.split(b"\r\n", 1)
                elif b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                else:
                    line, pending = pending.split(b"\r", 1)
                try:
                    decoded = line.decode("utf-8").rstrip("\r")
                except UnicodeDecodeError:
                    decoded = line.decode("gbk", errors="replace").rstrip("\r")
                self._emit_line(decoded)

        if pending:
            try:
                decoded = pending.decode("utf-8").rstrip("\r\n")
            except UnicodeDecodeError:
                decoded = pending.decode("gbk", errors="replace").rstrip("\r\n")
            if decoded:
                self._emit_line(decoded)

        # Wait for process to fully exit
        self.return_code = self.process.wait()
        self.end_time = datetime.now()
        _finish_job_shell_watch(self)
        call_id, sid = self._ui_ids()
        if call_id:
            state = "done" if (self.return_code or 0) == 0 else "error"
            emit_job_event(
                "job_status",
                {
                    "sid": sid,
                    "call_id": call_id,
                    "job_id": self.id,
                    "command": self.command,
                    "state": state,
                    "return_code": self.return_code,
                },
            )
        # The UI now knows the job ended — the agent does not. Hand it over.
        self._notify_agent()

    def _notify_agent(self) -> None:
        """Give the finished job's result to the agent that started it.

        The agent may be idle — its turn ended while the job was still running
        — or busy with something else. Either way it must learn the result:
        the ``job_status`` event only reaches the UI, so without this a
        background command could finish and nobody would ever hear about it.

        The ORDINARY queue is the right one. A running turn finishes first and
        picks the notification up afterwards, so a long job never interrupts
        work in progress; an idle agent picks it up right away.
        """
        if self._notified or not self.notify_agent:
            return
        self._notified = True
        try:
            from opensquad.input_hub import input_hub
        except Exception:
            logger.debug("[system] job %s: input_hub unavailable, no agent notify", self.id)
            return

        code = self.return_code
        ok = (code or 0) == 0
        tail = self.get_full_output(max_lines=200)
        if len(tail) > 4000:
            tail = "…(前面省略)…\n" + tail[-4000:]

        lines = [
            f"[后台任务已完成] job {self.id}",
            f"命令: {self.command}",
            f"状态: {'成功' if ok else '失败'}（退出码 {code}）",
        ]
        if tail.strip():
            lines.append("输出（末尾）:")
            lines.append(tail.rstrip())
        else:
            lines.append("输出: （无）")
        notice = "\n".join(lines)

        try:
            input_hub.push(
                notice,
                source="system",
                session_id=self.ui_sid or "",
            )
            logger.info(
                "[system] job %s finished; result pushed to the agent (sid=%s)",
                self.id,
                self.ui_sid or "-",
            )
        except Exception:
            logger.warning(
                "[system] job %s: could not push the result to the agent",
                self.id,
                exc_info=True,
            )

    def get_new_output(self, max_lines=50) -> str:
        """Get new output since the last check."""
        lines: list[str] = []
        try:
            while len(lines) < max_lines:
                lines.append(self.stdout_queue.get_nowait())
        except queue.Empty:
            pass
        return "\n".join(lines)

    def get_full_output(self, max_lines: int = 5000) -> str:
        """Cumulative output for UI / final tool_result (does not consume the queue)."""
        with self._log_lock:
            lines = list(self.output_log)
        if max_lines > 0 and len(lines) > max_lines:
            lines = lines[-max_lines:]
        return "\n".join(lines)

    def is_running(self) -> bool:
        if self.process is None:
            return False
        return self.process.poll() is None

    def stop(self):
        if self.process and self.is_running():
            pid = self.process.pid
            try:
                if platform.system() == "Windows":
                    # Use taskkill /F /T to force-kill the entire process tree.
                    # IMPORTANT: Do NOT call terminate() first — it kills the cmd.exe
                    # wrapper (shell=True), orphaning child processes and creating a
                    # PID-reuse race condition where taskkill may hit a recycled PID.
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        capture_output=True,
                        timeout=10,
                    )
                else:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
            except Exception:
                with contextlib.suppress(Exception):
                    self.process.kill()
            if self.ui_call_id:
                emit_job_event(
                    "job_status",
                    {
                        "sid": self.ui_sid,
                        "call_id": self.ui_call_id,
                        "job_id": self.id,
                        "command": self.command,
                        "state": "aborted",
                        "return_code": self.return_code,
                    },
                )


# Global job store — lives in ``_system_state`` so a module reload cannot orphan
# running jobs (see the import near the tool-call context block above).


def _shell_watch_begin() -> str | None:
    """Snapshot dirty baselines before a shell/CMD mutation."""
    try:
        from opensquad.utils.path_utils import get_workspace_root
        from opensquad.utils.session_changeset import prepare_shell_watch

        root = get_workspace_root()
        prepare_shell_watch(root)
        return root
    except Exception:
        return None


def _shell_watch_end(root: str | None) -> None:
    if not root:
        return
    try:
        from opensquad.utils.session_changeset import finish_shell_watch

        finish_shell_watch(root)
    except Exception:
        pass


def _finish_job_shell_watch(job: "Job") -> None:
    if getattr(job, "_shell_watch_done", False):
        return
    root = getattr(job, "_shell_watch_root", None)
    if not root:
        return
    job._shell_watch_done = True
    _shell_watch_end(root)


# --- Persistent shell session (to unify api_process into system namespace) ---
_DEFAULT_SESSION_ID = "default"


class ShellSession:
    def __init__(self, session_id: str, shell_type: str | None = None, working_directory: str | None = None):
        self.session_id = session_id
        self.shell_type = shell_type or ("cmd" if os.name == "nt" else "bash")
        self.working_directory = _resolve_working_directory(working_directory)
        # Owning chat session, captured at creation exactly like ``Job.ui_sid``.
        # A session-scoped abort needs it to recycle *this* session's shells —
        # a hung synchronous run_session_job has no job_id to match on — while
        # leaving sibling panes' shells (and their in-flight commands) alone.
        self.ui_sid = str(get_tool_call_context().get("sid") or "")
        self._command_lock = threading.Lock()
        shell = os.path.basename(self.shell_type).lower().removesuffix(".exe")
        self._powershell = shell in ("powershell", "pwsh")
        self._cmd = os.name == "nt" and shell == "cmd"
        self._prompt = f"__OS_PROMPT_{uuid.uuid4().hex}__"
        self._max_buffer_size = 10000
        self.output_buffer: deque[str] = deque(maxlen=self._max_buffer_size)
        self._output_ready = threading.Event()
        self._completion: re.Pattern[str] | None = None
        self._return_code: int | None = None
        self._truncated = False
        self._lock = threading.Lock()
        self.process: subprocess.Popen | None = None
        self._stop_event = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self._start_process()

    def _start_process(self):
        env = _noninteractive_shell_env()
        popen_kw: dict = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": env,
            "cwd": self.working_directory,
        }
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            popen_kw["startupinfo"] = si
            # A private console prevents chcp from changing the caller's terminal.
            popen_kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        argv = [self.shell_type]
        if self._powershell:
            # Set InputEncoding before PowerShell starts reading its command stream.
            init = (
                "$OutputEncoding = [Console]::InputEncoding = [Console]::OutputEncoding = "
                "[System.Text.UTF8Encoding]::new($false); "
                f"function prompt {{ '{self._prompt}' }}"
            )
            argv.extend(["-NoLogo", "-NonInteractive", "-NoExit", "-Command", init])
        elif self._cmd:
            env["_OPENSQUAD_SHELL_TEMP"] = tempfile.gettempdir()
            # /Q suppresses command echo. $+ is empty at base stack depth.
            argv.extend(["/D", "/Q", "/K", "chcp 65001>nul & prompt $+"])
        self.process = subprocess.Popen(argv, **popen_kw)

        self._stop_event.clear()
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    def _recycle(self, reason: str) -> None:
        """Kill a stuck shell (pager / hung foreground) and start a fresh one."""
        logger.warning("[system] recycling shell session %s (%s)", self.session_id, reason)
        try:
            self.close()
        except Exception:
            logger.debug("[system] recycle close failed sid=%s", self.session_id, exc_info=True)
        try:
            self._start_process()
        except Exception:
            logger.debug("[system] recycle start failed sid=%s", self.session_id, exc_info=True)

    def _ensure_alive(self) -> bool:
        if self.process is not None and self.process.poll() is None:
            return True
        self._recycle("shell-exited")
        return bool(self.process is not None and self.process.poll() is None)

    def _send_raw(self, cmd: str):
        if not self.process or not self.process.stdin:
            return
        self.process.stdin.write(cmd)
        self.process.stdin.flush()

    def _read_loop(self):
        process = self.process
        if not process or not process.stdout:
            return
        try:
            for line in iter(process.stdout.readline, ""):
                if self._stop_event.is_set() or process is not self.process:
                    break
                if self._powershell and self._prompt in line:
                    # Drop prompt + echoed command. Preserve any output
                    # printed without a trailing newline.
                    line = line.partition(self._prompt)[0]
                    if not line:
                        continue
                with self._lock:
                    if not self._completion or process is not self.process:
                        continue
                    match = self._completion.search(line)
                    if match:
                        self._return_code = int(match[1])
                        self._completion = None
                        line = line[: match.start()]
                    if line:
                        if len(self.output_buffer) == self.output_buffer.maxlen:
                            self._truncated = True
                        self.output_buffer.append(line)
                    # Batch ordinary output, but wake up immediately to report
                    # completion or drain a burst before it fills the buffer.
                    if match or len(self.output_buffer) == min(512, self._max_buffer_size):
                        self._output_ready.set()
        except Exception:
            logger.debug("[system] session %s stdout reader stopped", self.session_id, exc_info=True)
        finally:
            self._output_ready.set()

    @contextlib.contextmanager
    def _command_input(self, command: str):
        """CMD reads its input pipe byte by byte even with chcp 65001.
        Its batch reader understands UTF-8, including CJK paths and arguments.
        """
        if not self._cmd or command.isascii():
            yield command
            return
        script = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".cmd", delete=False)
        try:
            with script:
                script.write(command + "\n")
            # Keep the pipe ASCII even when the temp directory has a CJK name.
            yield f'"%_OPENSQUAD_SHELL_TEMP%\\{os.path.basename(script.name)}"'
        finally:
            with contextlib.suppress(OSError):
                os.unlink(script.name)

    def _framed_command(self, command: str, marker: str) -> str:
        """Print the status of the requested command immediately after it."""
        if self._powershell:
            return (
                f"$global:LASTEXITCODE=0\n{command}\n"
                f'if ($?) {{ Write-Output "{marker}0" }} '
                f'elseif ($LASTEXITCODE) {{ Write-Output "{marker}$LASTEXITCODE" }} '
                f'else {{ Write-Output "{marker}1" }}\n'
            )
        if self._cmd:
            # Echo and some other builtins leave the previous ERRORLEVEL intact.
            return f"ver >nul\n{command}\necho {marker}%ERRORLEVEL%\n"
        return f"{command}\nprintf '%s%d\\n' '{marker}' \"$?\"\n"

    def execute(self, command: str, timeout: float = 120.0) -> dict[str, Any]:
        # Parallel calls on one shell share stdin and the output buffer.
        with self._command_lock:
            command = _prepare_shell_command(command)
            denied = _sandbox_check(command)
            if denied:
                return {"status": "error", "message": denied}
            with self._command_input(command) as source:
                return self._execute(command, source, timeout)

    def _execute(self, command: str, source: str, timeout: float) -> dict[str, Any]:
        if not self._ensure_alive():
            return {
                "status": "error",
                "session_id": self.session_id,
                "reason": "shell_not_running",
                "message": f"Session shell is not running (session '{self.session_id}' could not be started).",
                "working_directory": self.working_directory,
                "hint": (
                    "The persistent shell for this session is dead and could not be restarted. "
                    "Create a new shell session, or use a tool that does not need one."
                ),
            }
        ctx = get_tool_call_context()
        ui_call_id = ctx.get("call_id", "")
        ui_sid = ctx.get("sid", "")

        marker = f"END_OF_COMMAND_{uuid.uuid4().hex}_"
        captured: deque[str] = deque(maxlen=self._max_buffer_size)
        with self._lock:
            self.output_buffer = deque(maxlen=self._max_buffer_size)
            self._output_ready.clear()
            self._return_code = None
            self._truncated = False
            self._completion = re.compile(re.escape(marker) + r"(-?\d{1,12})\s*$")

        if ui_call_id:
            emit_job_event(
                "job_status",
                {
                    "sid": ui_sid,
                    "call_id": ui_call_id,
                    "session_id": self.session_id,
                    "command": command,
                    "shell_type": self.shell_type,
                    "state": "running",
                },
            )

        self._send_raw(self._framed_command(source, marker))

        deadline = time.monotonic() + timeout

        def _drain_output() -> int | None:
            # Only emit fresh bytes. Length offsets are invalid after the
            # rolling result buffer has evicted its first line.
            with self._lock:
                lines = self.output_buffer
                self.output_buffer = deque(maxlen=self._max_buffer_size)
                self._output_ready.clear()
                code = self._return_code
                if len(captured) + len(lines) > self._max_buffer_size:
                    self._truncated = True
            captured.extend(lines)
            if ui_call_id and lines:
                chunk = "".join(lines)
                for offset in range(0, len(chunk), 32768):
                    emit_job_event(
                        "job_stdout",
                        {
                            "sid": ui_sid,
                            "call_id": ui_call_id,
                            "session_id": self.session_id,
                            "command": command,
                            "shell_type": self.shell_type,
                            "chunk": chunk[offset : offset + 32768],
                        },
                    )
            return code

        def _finish_status(state: str, return_code: int | None = None, reason: str | None = None) -> None:
            if not ui_call_id:
                return
            payload: dict[str, Any] = {
                "sid": ui_sid,
                "call_id": ui_call_id,
                "session_id": self.session_id,
                "command": command,
                "shell_type": self.shell_type,
                "state": state,
            }
            if return_code is not None:
                payload["return_code"] = return_code
            if reason:
                payload["reason"] = reason
            emit_job_event("job_status", payload)

        while True:
            return_code = _drain_output()
            if return_code is not None:
                _finish_status("done" if return_code == 0 else "failed", return_code)
                return {
                    "status": "success" if return_code == 0 else "error",
                    "return_code": return_code,
                    "session_id": self.session_id,
                    "shell_type": self.shell_type,
                    "working_directory": self.working_directory,
                    "data": "".join(captured).strip(),
                    **({"truncated": True} if self._truncated else {}),
                }
            if self._stop_event.is_set() or (self.process and self.process.poll() is not None):
                partial = "".join(captured)
                # ── Two very different causes used to share one sentence ──
                # `_stop_event` is only ever set by close() (user stop / session
                # teardown); a dead process with the event clear means the shell
                # died on its own. Reporting both as "Command aborted (shell
                # closed or process exited)" left the model unable to tell "the
                # run was interrupted" from "this shell is broken", and it
                # retried the same command 25 times under fresh session ids
                # (session 20260921_084718_9l88, 48 wasted rounds). Reason, exit
                # code and the captured output now travel with the result.
                if self._stop_event.is_set():
                    _finish_status("aborted", reason="session_stopped")
                    # Do NOT recycle here: the session was stopped on purpose and
                    # a fresh shell would silently undo that. `_ensure_alive()`
                    # lazily restarts one if the agent works in it again.
                    return {
                        "status": "error",
                        "session_id": self.session_id,
                        "reason": "session_stopped",
                        "message": "Command aborted: the shell session was stopped (user stop or session closed).",
                        "partial_data": partial,
                        "working_directory": self.working_directory,
                        "aborted": True,
                        "hint": "This is a deliberate interruption, not a tool failure. Do not retry automatically.",
                    }
                _exit_code = self.process.returncode if self.process else None
                _finish_status("aborted", return_code=_exit_code, reason="shell_exited")
                self._recycle("shell-exited-mid-command")
                return {
                    "status": "error",
                    "session_id": self.session_id,
                    "reason": "shell_exited",
                    "return_code": _exit_code,
                    "message": (
                        f"Command aborted: the shell process exited on its own "
                        f"(exit code {_exit_code}) before the command finished."
                    ),
                    "partial_data": partial,
                    "working_directory": self.working_directory,
                    "aborted": True,
                    "hint": (
                        "Anything the command printed before the shell died is in partial_data. "
                        "Do not blindly re-run it in a new session: check partial_data, the "
                        "working directory and the command itself first."
                    ),
                }
            if _user_stop_requested():
                partial = "".join(captured)
                _finish_status("aborted", reason="user_stop")
                self._recycle("user-stop")
                return {
                    "status": "error",
                    "session_id": self.session_id,
                    "reason": "user_stop",
                    "message": "Command aborted: the user requested a stop.",
                    "partial_data": partial,
                    "working_directory": self.working_directory,
                    "aborted": True,
                    "hint": "The user interrupted this run on purpose. Do not retry automatically — wait for the user.",
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._output_ready.wait(min(0.08, remaining))

        partial = "".join(captured)
        _finish_status("error", reason="timeout")
        # Hung pager / foreground process would otherwise block every later command.
        self._recycle("timeout")
        return {
            "status": "error",
            "session_id": self.session_id,
            "reason": "timeout",
            "message": f"Command timed out after {timeout}s (the shell was recycled).",
            "partial_data": partial,
            "working_directory": self.working_directory,
            "timed_out": True,
            "hint": "The command was killed for exceeding the timeout; whatever it printed is in partial_data.",
        }

    def close(self):
        self._stop_event.set()
        self._output_ready.set()
        proc = self.process
        self.process = None
        if proc:
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=10,
                    )
                else:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception:
                with contextlib.suppress(Exception):
                    proc.kill()
        t = self._reader_thread
        self._reader_thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2)


# Persistent shell sessions — same rationale as ``_JOBS``: kept in
# ``_system_state`` so a reload does not drop live shells.


_CLEANUP_INTERVAL_MINUTES = 30


def _cleanup_old_jobs():
    """Clean up jobs that have been finished for more than 30 minutes to prevent memory leaks."""
    now = datetime.now()
    to_remove = []
    for jid, job in _JOBS.items():
        if not job.is_running() and job.end_time:
            elapsed = (now - job.end_time).total_seconds()
            if elapsed > _CLEANUP_INTERVAL_MINUTES * 60:
                to_remove.append(jid)
    for jid in to_remove:
        del _JOBS[jid]
    if to_remove:
        logger.info(f"Cleaned up {len(to_remove)} old jobs: {to_remove}")


def _resolve_shell_session_id(session_id: str | None) -> str:
    """Shell key for a call that may not name one.

    An explicit ``session_id`` is the model's own shell label and always wins —
    real sessions use labels like ``gitcheck`` / ``mc_build`` to keep separate
    shells on purpose. Otherwise the shell belongs to the CHAT session making
    the call: with a single ``"default"`` key, two parallel panes shared one
    shell, including its cwd, environment and pending output. Separate
    shells also let panes run independent commands concurrently. CLI and other sid-less callers
    keep landing on ``"default"``.
    """
    explicit = (session_id or "").strip()
    if explicit:
        return explicit
    try:
        chat_sid = str(get_tool_call_context().get("sid") or "").strip()
    except Exception:
        chat_sid = ""
    return chat_sid or _DEFAULT_SESSION_ID


def _get_or_create_session(
    session_id: str | None = None, working_directory: str | None = None, shell_type: str | None = None
) -> ShellSession:
    key = _resolve_shell_session_id(session_id)
    sess = _SESSIONS.get(key)
    if sess is None:
        resolved_cwd = _resolve_working_directory(working_directory)
        if not _is_path_safe(resolved_cwd):
            raise ValueError(f"working_directory outside workspace: {resolved_cwd}")
        sess = ShellSession(session_id=key, shell_type=shell_type, working_directory=resolved_cwd)
        _SESSIONS[key] = sess
    return sess


def create_shell_session(
    session_id: str | None = None, working_directory: str | None = None, shell_type: str | None = None
) -> dict[str, Any]:
    """Create a persistent shell session under system namespace."""
    try:
        sess = _get_or_create_session(session_id=session_id, working_directory=working_directory, shell_type=shell_type)
        return {
            "status": "success",
            "session_id": sess.session_id,
            "shell_type": sess.shell_type,
            "working_directory": sess.working_directory,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def run_session_job(
    command: str,
    timeout: float = 120.0,
    session_id: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Run command in persistent shell session. Uses the same shell per session_id.

    WARNING: If a previous command in this session started a foreground process
    (e.g. npm run dev, python server.py), this call will BLOCK until that process
    exits, then time out. For long-running services, use start_job instead.

    Args:
        command:    Command-line string to execute.
        timeout:    Seconds to wait for completion (default 120).
        session_id: Persistent shell session id (one shell per session). Omit to
            use the shell belonging to the current chat session.
        description: MANDATORY in practice — one short line explaining WHY this
            command is run (its purpose/goal, e.g. "查看目录结构以定位配置文件").
            Always include it; it is shown to the user in the tool-flow UI instead
            of the raw command.
    """
    watch_root = _shell_watch_begin()
    try:
        sess = _get_or_create_session(session_id=session_id)
        return sess.execute(command=command, timeout=timeout)
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        _shell_watch_end(watch_root)


def get_shell_session_status(session_id: str | None = None) -> dict[str, Any]:
    """Get status of a shell session."""
    try:
        sess = _get_or_create_session(session_id=session_id)
        alive = bool(sess.process and sess.process.poll() is None)
        return {
            "status": "success",
            "session_id": sess.session_id,
            "shell_type": sess.shell_type,
            "working_directory": sess.working_directory,
            "pid": sess.process.pid if sess.process else None,
            "alive": alive,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def restart_shell_session(session_id: str | None = None) -> dict[str, Any]:
    """Restart a shell session while preserving its configured shell/cwd."""
    try:
        key = _resolve_shell_session_id(session_id)
        old = _SESSIONS.get(key)
        old_cwd = old.working_directory if old else _resolve_working_directory(None)
        old_shell = old.shell_type if old else ("cmd" if os.name == "nt" else "bash")
        if old:
            old.close()
            _SESSIONS.pop(key, None)
        sess = ShellSession(session_id=key, shell_type=old_shell, working_directory=old_cwd)
        _SESSIONS[key] = sess
        return {
            "status": "success",
            "session_id": sess.session_id,
            "shell_type": sess.shell_type,
            "working_directory": sess.working_directory,
            "pid": sess.process.pid if sess.process else None,
            "alive": True,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def close_shell_session(session_id: str | None = None) -> dict[str, Any]:
    """Close and remove a shell session."""
    key = _resolve_shell_session_id(session_id)
    sess = _SESSIONS.get(key)
    if not sess:
        return {"status": "error", "message": f"Session {key} not found."}
    sess.close()
    _SESSIONS.pop(key, None)
    return {"status": "success", "message": f"Session {key} closed."}


def list_shell_sessions() -> dict[str, Any]:
    """List active shell sessions."""
    items = []
    for sid, sess in _SESSIONS.items():
        items.append(
            {
                "session_id": sid,
                "shell_type": sess.shell_type,
                "working_directory": sess.working_directory,
                "pid": sess.process.pid if sess.process else None,
                "alive": bool(sess.process and sess.process.poll() is None),
            }
        )
    return {"status": "success", "count": len(items), "sessions": items}


def _user_stop_requested() -> bool:
    try:
        from opensquad.input_hub import input_hub

        return bool(input_hub.is_stop_requested())
    except Exception:
        return False


def abort_all_tool_processes(reason: str = "user stop", session_id: str | None = None) -> dict[str, Any]:
    """Force-stop Jobs, ShellSessions, and any child OS processes.

    Called from ``input_hub.request_stop()`` so UI Stop actually unblocks hung
    tools (git/cmd/shell) instead of waiting for their natural timeout.

    When *session_id* is set, only Jobs and ShellSessions owned by that chat
    sid are aborted. Sibling panes' shells and their OS children are left alone.
    """
    stopped_jobs = 0
    closed_sessions = 0
    killed_children = 0
    sid_filter = (session_id or "").strip()

    for job in list(_JOBS.values()):
        try:
            if sid_filter and str(getattr(job, "ui_sid", "") or "") != sid_filter:
                continue
            if job.is_running():
                job.stop()
                stopped_jobs += 1
            elif job.ui_call_id:
                emit_job_event(
                    "job_status",
                    {
                        "sid": job.ui_sid,
                        "call_id": job.ui_call_id,
                        "job_id": job.id,
                        "command": job.command,
                        "state": "aborted",
                        "return_code": job.return_code,
                    },
                )
        except Exception:
            logger.debug("[system] abort job failed", exc_info=True)

    if sid_filter:
        with _JOB_UI_META_LOCK:
            pending_meta = [
                (jid, meta) for jid, meta in list(_JOB_UI_META.items()) if str(meta.get("sid") or "") == sid_filter
            ]
            for jid, _meta in pending_meta:
                _JOB_UI_META.pop(jid, None)
        for jid, meta in pending_meta:
            call_id = meta.get("call_id") or ""
            if not call_id:
                continue
            emit_job_event(
                "job_status",
                {
                    "sid": meta.get("sid", ""),
                    "call_id": call_id,
                    "job_id": jid,
                    "command": meta.get("command", ""),
                    "state": "aborted",
                },
            )
        # Shells belonging to the stopped session only. A hung synchronous
        # run_session_job never got a job_id, so filtering Jobs alone left the
        # very thing that blocks the turn alive — it kept hanging until the tool
        # timeout. Sibling panes' shells stay untouched (`sess.close()` tree-kills
        # this shell's own children, so no process sweep is needed here).
        for shell_sid in list(_SESSIONS.keys()):
            sess = _SESSIONS.get(shell_sid)
            if sess is None or str(getattr(sess, "ui_sid", "") or "") != sid_filter:
                continue
            try:
                _SESSIONS.pop(shell_sid, None)
                sess.close()
                closed_sessions += 1
            except Exception:
                logger.debug("[system] abort owned shell failed sid=%s", shell_sid, exc_info=True)
        logger.info(
            "[system] abort_all_tool_processes(%s, sid=%s): jobs=%d shells=%d (session-scoped, siblings kept)",
            reason,
            sid_filter,
            stopped_jobs,
            closed_sessions,
        )
        return {
            "jobs": stopped_jobs,
            "sessions": closed_sessions,
            "children": 0,
            "session_id": sid_filter,
        }

    for sid in list(_SESSIONS.keys()):
        try:
            sess = _SESSIONS.pop(sid, None)
            if sess is not None:
                sess.close()
                closed_sessions += 1
        except Exception:
            logger.debug("[system] abort shell session failed sid=%s", sid, exc_info=True)

    # Emit aborted for any remaining registered UI metas (e.g. race with reader thread)
    with _JOB_UI_META_LOCK:
        pending_meta = list(_JOB_UI_META.items())
        _JOB_UI_META.clear()
    for jid, meta in pending_meta:
        call_id = meta.get("call_id") or ""
        if not call_id:
            continue
        emit_job_event(
            "job_status",
            {
                "sid": meta.get("sid", ""),
                "call_id": call_id,
                "job_id": jid,
                "command": meta.get("command", ""),
                "state": "aborted",
            },
        )

    try:
        me = psutil.Process()
        children = me.children(recursive=True)
        for child in children:
            try:
                child.kill()
                killed_children += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
            except Exception:
                logger.debug("[system] kill child pid failed", exc_info=True)
        _, alive = psutil.wait_procs(children, timeout=1.0)
        for child in alive:
            with contextlib.suppress(Exception):
                child.kill()
    except Exception:
        logger.debug("[system] abort child processes failed", exc_info=True)

    logger.info(
        "[system] abort_all_tool_processes(%s): jobs=%d sessions=%d children=%d",
        reason,
        stopped_jobs,
        closed_sessions,
        killed_children,
    )
    return {
        "status": "success",
        "reason": reason,
        "stopped_jobs": stopped_jobs,
        "closed_sessions": closed_sessions,
        "killed_children": killed_children,
    }


# --- Tool functions exposed to the agent ---


def start_job(
    command: str,
    wait_seconds: float = 3.0,
    working_directory: str | None = None,
    blocking: bool = False,
    max_wait_seconds: float | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """
    Start a background command job.
    Suitable for time-consuming tasks (e.g. npm install, running a server, long scripts, large compilations).

    Behavior:
    - blocking=False (default): waits up to wait_seconds, then returns job_id for polling if still running.
    - blocking=True: waits until the command fully exits, then returns final output.
      You can set max_wait_seconds as a safety guard to avoid waiting forever.

    Difference from api_process.run_command:
    - start_job(blocking=True) can mimic synchronous waiting.
    - api_process still provides persistent shell context (cd/env state carry-over), while jobs are process-isolated.

    Working directory behavior:
    - If working_directory is omitted, defaults to current workspace root (same as api_process default)
    - Relative path is resolved against workspace root
    - Absolute path is supported but must remain inside workspace

    Args:
        command:           Command-line string to execute.
        wait_seconds:      Maximum wait seconds after start (default 3s). Ignored when blocking=True.
        working_directory: Optional working directory for this job.
        blocking:          Whether to block until completion.
        max_wait_seconds:  Optional safety timeout when blocking=True. If exceeded, returns completed=False and keep job running.
        description:       MANDATORY in practice — one short line explaining WHY this
                           command is run (its purpose/goal, e.g. "启动开发服务器以便预览页面").
                           Always include it; it is shown to the user in the tool-flow UI instead
                           of the raw command.
    """
    _cleanup_old_jobs()
    command = _prepare_shell_command(command)
    denied = _sandbox_check(command)
    if denied:
        return {"status": "error", "message": denied}

    resolved_cwd = _resolve_working_directory(working_directory)
    if not _is_path_safe(resolved_cwd):
        return {
            "status": "error",
            "message": f"Security Denied: working_directory outside workspace: {resolved_cwd}",
        }

    job_id = str(uuid.uuid4())[:8]
    ctx = get_tool_call_context()
    job = Job(job_id, command, working_directory=resolved_cwd)
    # Prefer freshly-read context in case Job init raced an empty ContextVar
    if not job.ui_call_id and ctx.get("call_id"):
        job.ui_call_id = ctx.get("call_id", "")
        job.ui_sid = ctx.get("sid", "")
    if not job.ui_call_id:
        logger.warning(
            "[system] start_job %s has empty call_id — CMD panel will not receive live stdout",
            job_id,
        )

    _JOBS[job_id] = job
    _register_job_ui_meta(
        job_id,
        call_id=job.ui_call_id,
        sid=job.ui_sid,
        command=command,
    )

    watch_root = _shell_watch_begin()
    job._shell_watch_root = watch_root

    success, msg = job.start()

    if not success:
        _finish_job_shell_watch(job)
        _pop_job_ui_meta(job_id)
        _JOBS.pop(job_id, None)
        return {"status": "error", "message": f"Failed to start job: {msg}"}

    if job.ui_call_id:
        emit_job_event(
            "job_status",
            {
                "sid": job.ui_sid,
                "call_id": job.ui_call_id,
                "job_id": job_id,
                "command": command,
                "state": "running",
            },
        )

    def _relay_full_output(last_len: int) -> int:
        """Push any newly accumulated log lines to the web UI (wait-loop backup)."""
        job.emit_ui_catchup()
        return last_len

    ui_out_len = 0

    # -- Blocking mode: wait until job exits (with optional safety timeout) --
    if blocking:
        # The caller waits for the result and gets it as this tool's own
        # result — pushing it as well would hand the agent the same work twice.
        job.notify_agent = False
        started_at = time.time()
        while job.is_running():
            # NOTE: start_job() is called via ToolRegistry.call() which wraps
            # sync tools in run_in_executor, so we're always in a thread and
            # time.sleep() does not block the event loop.
            if _user_stop_requested():
                with contextlib.suppress(Exception):
                    job.stop()
                return {
                    "status": "error",
                    "completed": False,
                    "blocking": True,
                    "aborted": True,
                    "message": "Job aborted by user stop",
                    "job_id": job_id,
                    "command": command,
                    "working_directory": resolved_cwd,
                    "output": job.get_new_output(max_lines=200),
                }
            ui_out_len = _relay_full_output(ui_out_len)
            time.sleep(0.1)
            if max_wait_seconds is not None and max_wait_seconds >= 0:
                if (time.time() - started_at) >= max_wait_seconds:
                    return {
                        "status": "success",
                        "completed": False,
                        "blocking": True,
                        "message": (
                            f"Blocking wait exceeded max_wait_seconds={max_wait_seconds}s. "
                            f"Job is still running; use check_job('{job_id}') to continue polling or stop_job('{job_id}') to terminate."
                        ),
                        "job_id": job_id,
                        "command": command,
                        "working_directory": resolved_cwd,
                    }
        ui_out_len = _relay_full_output(ui_out_len)
        output = job.get_new_output(max_lines=2000)
        elapsed = round((job.end_time - job.start_time).total_seconds(), 2) if job.end_time and job.start_time else None
        return {
            "status": "success",
            "completed": True,
            "blocking": True,
            "job_id": job_id,
            "command": command,
            "working_directory": resolved_cwd,
            "return_code": job.return_code,
            "output": output or "(no output)",
            "elapsed_seconds": elapsed,
        }

    # -- Non-blocking mode: wait window then return job_id if still running --
    if wait_seconds > 0:
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if _user_stop_requested():
                with contextlib.suppress(Exception):
                    job.stop()
                return {
                    "status": "error",
                    "completed": False,
                    "blocking": False,
                    "aborted": True,
                    "message": "Job aborted by user stop",
                    "job_id": job_id,
                    "command": command,
                    "working_directory": resolved_cwd,
                    "output": job.get_new_output(max_lines=200),
                }
            time.sleep(0.1)
            ui_out_len = _relay_full_output(ui_out_len)
            if not job.is_running():
                # Task completed within the wait window; collect all output and return directly
                ui_out_len = _relay_full_output(ui_out_len)
                output = job.get_new_output(max_lines=500)
                elapsed = (
                    round((job.end_time - job.start_time).total_seconds(), 2)
                    if job.end_time and job.start_time
                    else None
                )
                return {
                    "status": "success",
                    "completed": True,
                    "blocking": False,
                    "job_id": job_id,
                    "command": command,
                    "working_directory": resolved_cwd,
                    "return_code": job.return_code,
                    "output": output or "(no output)",
                    "elapsed_seconds": elapsed,
                }

    # Exceeded wait window; task is still running
    return {
        "status": "success",
        "completed": False,
        "blocking": False,
        "message": (f"Job is still running after {wait_seconds}s. Use check_job('{job_id}') to poll for results."),
        "job_id": job_id,
        "command": command,
        "working_directory": resolved_cwd,
    }


def check_job(job_id: str) -> dict[str, Any]:
    """
    Check the status of a background job and get the **latest** output.
    Note: Only returns new logs since the last check; does not return full history.

    Args:
        job_id: ID returned by start_job.
    """
    job = _JOBS.get(job_id)
    if not job:
        return {"status": "error", "message": f"Job ID {job_id} not found."}

    is_running = job.is_running()
    new_output = job.get_new_output()

    # Catch up any lines the reader thread couldn't emit (e.g. empty call_id at start).
    job.emit_ui_catchup()
    meta = _peek_job_ui_meta(job_id)
    call_id = job.ui_call_id or meta.get("call_id", "")
    sid = job.ui_sid or meta.get("sid", "")
    if call_id and not is_running:
        state = "done" if (job.return_code or 0) == 0 else "error"
        emit_job_event(
            "job_status",
            {
                "sid": sid,
                "call_id": call_id,
                "job_id": job_id,
                "command": job.command,
                "state": state,
                "return_code": job.return_code,
            },
        )

    status_str = (
        "RUNNING"
        if is_running
        else (f"FINISHED (Code: {job.return_code})" if job.return_code is not None else "UNKNOWN")
    )

    return {
        "status": "success",
        "data": {
            "job_id": job_id,
            "state": status_str,
            "new_output": new_output or "(No new output)",
            "return_code": job.return_code,
            "working_directory": job.working_directory,
        },
    }


def stop_job(job_id: str) -> dict[str, Any]:
    """
    Force-terminate a background job.
    """
    job = _JOBS.get(job_id)
    if not job:
        return {"status": "error", "message": f"Job ID {job_id} not found."}

    job.stop()
    return {"status": "success", "message": f"Job {job_id} terminated."}


def list_jobs() -> dict[str, Any]:
    """
    List all active or recently finished background jobs.
    """
    data = []

    for jid, job in _JOBS.items():
        state = "RUNNING" if job.is_running() else "FINISHED"
        data.append(
            {
                "id": jid,
                "command": job.command[:50] + "..." if len(job.command) > 50 else job.command,
                "state": state,
                "working_directory": job.working_directory,
                "start_time": job.start_time.strftime("%H:%M:%S") if job.start_time else "-",
            }
        )

    return {"status": "success", "count": len(data), "jobs": data}


def write_binary_file(path: str, data_base64: str) -> dict[str, Any]:
    """
    Write a base64 string to the specified file.

    Args:
        path: Target file path (safe path within the project).
        data_base64: Base64-encoded file content (without data: prefix).
    """
    if not _is_path_safe(path):
        return {"status": "error", "message": "Security Denied: Path outside project."}
    try:
        import base64

        if not data_base64:
            return {"status": "error", "message": "No data provided."}
        data = base64.b64decode(data_base64)
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return {"status": "success", "message": f"File written: {path}", "size": len(data)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# --- Original system functions ---


def get_system_info() -> dict[str, Any]:
    """Get core information about the current system, such as OS, CPU, memory, etc."""
    try:
        mem = psutil.virtual_memory()
        return {
            "status": "success",
            "data": {
                "os": platform.system(),
                "os_release": platform.release(),
                "cpu_count": psutil.cpu_count(),
                "memory_total_gb": round(mem.total / (1024**3), 2),
                "memory_available_gb": round(mem.available / (1024**3), 2),
                "current_path": _get_workspace_root(),
                "python_version": platform.python_version(),
            },
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def get_time() -> dict[str, Any]:
    """Get the current system time."""
    now = datetime.now()
    return {
        "status": "success",
        "data": {
            "datetime": now.strftime("%Y-%m-%d %H:%M:%S"),
            "timestamp": int(time.time()),
            "timezone": time.tzname[0],
        },
    }


async def wait(seconds: float, interruptible: bool = True) -> dict[str, Any]:
    """
    Pause agent execution for a specified number of seconds.

    Args:
        seconds: Seconds to wait (must be positive).
        interruptible: Whether wakeup by external events is allowed (default True).
            - True: use interruptible sleep; can be woken by group messages or other external events
                    (suitable for waiting on user replies)
            - False: use fixed wait; cannot be interrupted (suitable for API rate limiting, retry intervals, etc.)

    Returns:
        Non-interruptible mode:
            Success: {"status": "success", "message": "Wait completed for {seconds}s."}
            Failure: {"status": "error", "message": "error message"}

        Interruptible mode:
            Returns {
                "status": "success",
                "wake_type": "natural" | "interrupted",
                "planned_seconds": int,
                "actual_seconds": float,
                "wake_reason": str,
                "wake_time": str
            }

    Usage tips:
        - Fixed delay, no interruption needed: wait(5, interruptible=False)
        - Waiting for group chat reply, can be woken: wait(300, interruptible=True)
    """
    try:
        sec = float(seconds)
        if sec < 0:
            raise ValueError("Seconds must be positive")

        # Interruptible mode: use sleep_controller
        if interruptible:
            if sleep_controller is None:
                return {
                    "status": "error",
                    "message": "Interruptible sleep not available (sleep_controller not imported)",
                }
            try:
                from ..state_manager import state_manager

                await state_manager.set_state("sleeping")
            except Exception:
                pass
            wake_info = await sleep_controller.sleep(int(sec))
            try:
                from ..state_manager import state_manager

                await state_manager.set_state("idle")
            except Exception:
                pass
            return {"status": "success", **wake_info}

        # Non-interruptible mode: use asyncio.sleep
        else:
            await asyncio.sleep(sec)
            return {"status": "success", "message": f"Wait completed for {sec}s."}

    except Exception as e:
        return {"status": "error", "message": str(e)}


# Import web tools for convenient access
from .web import send_file as _web_send_file
from .web import send_message as _web_send_message


def send_file_to_web(file_paths, message: str = "", agent_id: str = "") -> dict:
    """
    Send one or more files to the AI Web chat panel.
    Supports images (displayed inline), videos, audio, and any other file type.

    Args:
        file_paths: List of absolute file paths or single path string. E.g., ["C:/data/chart.png"] or "C:/data/chart.png"
        message: Optional accompanying text message
        agent_id: Optional explicit target agent_id. Recommended in multi-agent runtime.

    Returns:
        Dict with status and message

    Example:
        send_file_to_web(file_paths=["C:/workspace/chart.png"], message="分析结果")
        send_file_to_web(file_paths="C:/workspace/chart.png", message="分析结果")
    """
    import json

    # Handle different input types
    if isinstance(file_paths, str):
        # Try to parse as JSON array
        try:
            parsed = json.loads(file_paths)
            file_paths = parsed if isinstance(parsed, list) else [file_paths]
        except json.JSONDecodeError:
            # It's a single string path
            file_paths = [file_paths]
    elif not isinstance(file_paths, list):
        file_paths = [str(file_paths)]

    return _web_send_file(file_paths=file_paths, message=message, agent_id=agent_id)


def send_message_to_web(content: str, agent_id: str = "") -> dict:
    """
    Send a text message to the AI Web chat panel.

    Args:
        content: Message text to send
        agent_id: Optional explicit target agent_id. Recommended in multi-agent runtime.

    Returns:
        Dict with status and message

    Example:
        send_message_to_web(content="分析完成！")
    """
    return _web_send_message(content=content, agent_id=agent_id)


async def set_state(state: str) -> dict[str, Any]:
    """
    Update this agent's internal state. Controls message filtering and behavior mode.

    States:
    - `idle`: Idle — receive all messages from group chat
    - `working`: Working — filter group messages, focus on current task
    - `sleeping`: (Set automatically by `wait()` in interruptible mode; do not call manually)

    Args:
        state: State name, one of: "idle", "working"

    Returns:
        Dict with status and result

    Example:
        set_state(state="working")  # Focus on current task
        set_state(state="idle")     # Resume listening to all messages
    """
    valid_states = ["idle", "working", "sleeping"]
    state_lower = state.strip().lower()
    if state_lower not in valid_states:
        return {"status": "error", "message": f"Invalid state: {state!r}. Must be one of {valid_states}"}
    try:
        from ..state_manager import state_manager

        await state_manager.set_state(state_lower)
    except Exception as e:
        return {"status": "error", "message": f"Failed to set state: {e}"}
    return {"status": "success", "message": f"State changed to '{state_lower}'."}


async def get_wake_mode() -> dict[str, Any]:
    """
    Query this agent's current wake mode, which controls which group-chat messages wake you from idle.

    Wake modes:
    - `strict`: only messages that @mention you (and replies received while you are sleeping/awaiting a reply) wake you. The default for multi-agent groups — prevents every agent from waking on every line.
    - `normal`: every group message wakes you. Use when you should follow the whole conversation.

    Useful when joining a collaboration mid-stream to decide whether you need to switch modes.

    Returns:
        Dict with status and the current wake_mode, e.g. {"status": "success", "wake_mode": "strict"}

    Example:
        get_wake_mode()  # check current mode before deciding whether to switch
    """
    try:
        from ..state_manager import state_manager

        mode = await state_manager.get_wake_mode()
    except Exception as e:
        return {"status": "error", "message": f"Failed to get wake mode: {e}"}
    return {"status": "success", "wake_mode": mode}


async def set_wake_mode(mode: str) -> dict[str, Any]:
    """
    Switch this agent's wake mode at runtime — controls which group-chat messages wake you from idle.

    Modes:
    - `strict`: only @mentions (and replies received while you are sleeping/awaiting a reply) wake you. Recommended for multi-agent groups to avoid noise and duplicate responses.
    - `normal`: every group-chat message wakes you. Use when you are the sole agent or should actively follow the entire conversation.

    The change takes effect immediately and is persisted across restarts.

    Args:
        mode: Wake mode name, one of: "strict", "normal"

    Returns:
        Dict with status and result

    Example:
        set_wake_mode(mode="normal")   # Wake on every group message
        set_wake_mode(mode="strict")   # Only wake on @mentions (multi-agent groups)
    """
    valid_modes = ["strict", "normal"]
    if not isinstance(mode, str):
        return {"status": "error", "message": f"Invalid mode type: {type(mode).__name__}. Must be a string."}
    mode_lower = mode.strip().lower()
    if mode_lower not in valid_modes:
        return {"status": "error", "message": f"Invalid wake mode: {mode!r}. Must be one of {valid_modes}"}
    try:
        from ..state_manager import state_manager

        await state_manager.set_wake_mode(mode_lower)
    except Exception as e:
        return {"status": "error", "message": f"Failed to set wake mode: {e}"}
    return {"status": "success", "message": f"Wake mode changed to '{mode_lower}'.", "wake_mode": mode_lower}
