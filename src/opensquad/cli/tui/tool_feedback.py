"""Normalize gateway tool events for the terminal without parsing rendered text."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from opensquad.cli.tui.i18n import t
from opensquad.cli.tui.redact import redact_tool_text
from opensquad.cli.tui.side_stream import is_delegate_tool, is_shell_tool

_ERROR_PREFIX = re.compile(
    r"^(?:\[error\]|error\b[:： ]|failed\b[:： ]|failure:|exception:|traceback \(most recent call last\)"
    r"|permission denied\b|[\w.]+(?:Error|Exception):|错误[:：]|失败[:：]|✗|❌)",
    re.I,
)
_EXIT_CODE = re.compile(
    r"^(?:process exited with |exit[_ ]code|return[_ ]code|returncode)\s*[:=]?\s*(-?\d+)\b", re.I | re.M
)
_FAILED = {"error", "failed", "failure", "timeout", "timed_out", "denied", "rejected", "blocked"}
_STOPPED = {"aborted", "cancelled", "canceled", "stopped", "interrupted"}


def _as_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.lstrip().startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except (ValueError, RecursionError):
            pass
    return {}


def _display(raw: Any, limit: int = 12000) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (dict, list)):
        raw = json.dumps(raw, ensure_ascii=False)
    text = redact_tool_text(str(raw))
    return text if len(text) <= limit else text[:limit] + "…"


def _line(value: Any, limit: int = 120) -> str:
    return " ".join(_display(value, limit).split())


def _target(args: dict[str, Any]) -> str:
    # Only promote short identifying fields. In particular browser_type.text,
    # file contents and arbitrary tool input stay out of the compact transcript.
    for key in (
        "description",
        "file_path",
        "path",
        "filename",
        "file",
        "directory",
        "url",
        "ref",
        "selector",
        "pattern",
        "query",
        "command",
        "cmd",
        "task",
    ):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            if key == "url":
                value = value.partition("?")[0].partition("#")[0]
            return _line(value, 88)
    return ""


def _outcome(payload: dict[str, Any], result: Any, shell: bool) -> tuple[str, str]:
    """Use structured outcomes first. A filename or successful output may contain 'error'."""
    parsed = _as_object(result)
    data = {**payload, **parsed, **_as_object(payload.get("outcome"))}
    state = str(data.get("status") or data.get("state") or "").strip().lower()
    reason = str(data.get("reason") or "")
    error = data.get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("detail") or error
    message = error or data.get("message") or data.get("stderr") or reason
    code = next(
        (data[k] for k in ("return_code", "exit_code", "returncode", "exitCode") if data.get(k) is not None), None
    )
    text = result.strip() if isinstance(result, str) and not parsed else ""
    if shell and code is None and (match := _EXIT_CODE.search(text)):
        code = match[1]
    # The wire format permits integer strings. Avoid converting unbounded
    # tool output to an int in the socket reader.
    code_text = str(code).strip() if code is not None else ""
    numeric_code = bool(re.fullmatch(r"-?[0-9]+", code_text))
    bad_code = numeric_code and bool(code_text.lstrip("-0"))
    code_label = _line(code_text, 14)
    if (state in _STOPPED and reason != "shell_exited") or reason in ("user_stop", "session_stopped"):
        return "stopped", _line(message or text)
    failed = (
        state in _FAILED
        or reason == "shell_exited"
        or error
        or data.get("is_error")
        or data.get("isError")
        or data.get("ok") is False
        or data.get("success") is False
        or data.get("timed_out")
        or data.get("aborted")
        or bad_code
    )
    if not failed and not state and data.get("ok") is not True and data.get("success") is not True:
        failed = bool(_ERROR_PREFIX.match(text))
    if failed:
        output = (data.get("data") or data.get("stdout")) if shell else ""
        detail = _line(message or text or data.get("detail") or output)
        if bad_code:
            detail = f"exit {code_label}" + (f" · {detail}" if detail else "")
        return "error", detail
    if state in ("running", "started", "queued", "pending"):
        return "started", _line(data.get("job_id") or "")
    if shell and numeric_code:
        return "done", f"exit {code_label}"
    return "done", ""


def _shell_output(body: Any) -> str:
    """Show actual output lines and retain the end of long build/test logs."""
    data = _as_object(body)
    if data:
        chunks = []
        for key in ("data", "stdout", "stderr", "partial_data", "hint"):
            value = data.get(key)
            if isinstance(value, str) and value.strip() and value not in chunks:
                chunks.append(value.rstrip())
        if not chunks:
            return _display(body)
        text = ("…\n" if data.get("truncated") else "") + "\n".join(chunks)
    elif isinstance(body, str):
        text = body
    else:
        return _display(body)
    text = redact_tool_text(text)
    if len(text) > 12000:
        text = text[:3997] + "\n…\n" + text[-8000:]
    return text


@dataclass(frozen=True, slots=True)
class ToolEvent:
    name: str
    call_id: str
    state: str
    target: str = ""
    arguments: str = ""
    detail: str = ""
    summary: str = ""
    when: float = field(default_factory=time.monotonic, compare=False)

    @property
    def channel(self) -> str:
        if is_shell_tool(self.name):
            return "shell"
        if is_delegate_tool(self.name):
            return "sub"
        return ""

    @property
    def marker(self) -> str:
        return {
            "progress": "⚙",
            "error": "✗",
            "stopped": "■",
            "interrupted": "?",
            "started": "↗",
            "paused": "Ⅱ",
            "review": "↻",
        }.get(self.state, "✓")

    def plain(self) -> str:
        fields = (self.name, self.target, self.summary)
        return f"  {self.marker} " + " · ".join(field for field in fields if field)


def tool_event(payload: Any, *, result: bool = False) -> ToolEvent:
    data = payload if isinstance(payload, dict) else {}
    name = _line(data.get("name") or data.get("tool") or data.get("tool_name") or "tool", 96)
    call_id = str(data.get("id") or data.get("call_id") or data.get("tool_call_id") or "").strip()
    raw_args = data.get("arguments") or data.get("args") or data.get("input") or {}
    args = _as_object(raw_args)
    target = _target(args)
    # Form values can be private even if the field has a neutral name.
    if name.lower().endswith(("browser_type", "browser_fill", "browser_fill_form")):
        args = {k: v for k, v in args.items() if k in {"ref", "selector", "submit", "element"}}
        raw_args = args
    arguments = _display(args or raw_args, 4000) if raw_args and raw_args != "{}" else ""
    if not result:
        return ToolEvent(name, call_id, "progress", target, arguments)
    body = next(
        (data[k] for k in ("result", "output", "text", "content", "message", "error") if data.get(k) is not None),
        "" if data else payload,
    )
    shell = is_shell_tool(name)
    if shell:
        body = _as_object(body) or body
    state, summary = _outcome(data, body, shell)
    if "browser" in name.lower() or "playwright" in name.lower():
        code = _as_object(data.get("outcome")).get("code") or _as_object(body).get("code")
        if code == "user_in_control":
            state, summary = "paused", t("browser_handback")
        elif code in ("refresh_required", "stale_tab", "stale_document"):
            state, summary = "review", t("browser_reread")
    detail = _shell_output(body) if shell else _display(body)
    return ToolEvent(name, call_id, state, target, arguments, detail, summary)
