"""Screen-capture backends for the screenshot plugin — no pip dependency.

The Agent Python is not guaranteed any third-party package (the packaged runtime
ships neither Pillow nor mss), so this module imports none: it drives the
platform's own capture tool with an argv list (never a shell string), and reports
a missing backend as an error rather than returning a black or empty image.

Backends: Windows (Windows PowerShell + System.Drawing) and macOS
(``screencapture``). Any other platform raises ``CaptureError`` naming what is
missing — a silently unsupported platform is worse than a loud one.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys

from opensquad.proc_text import native_text_kwargs

TIMEOUT_S = 30

# VirtualScreen is the union of every display, so one PNG holds the whole desktop.
# The output path travels through the environment instead of being interpolated
# into the script: the workspace path can contain spaces or quotes.
_WINDOWS_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$vs = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bmp = New-Object System.Drawing.Bitmap($vs.Width, $vs.Height)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($vs.X, $vs.Y, 0, 0, $bmp.Size)
$bmp.Save($env:OSQ_SCREENSHOT_OUT, [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose()
$bmp.Dispose()
"""


class CaptureError(RuntimeError):
    """Screen capture could not be performed. The message is user-facing."""


def _run(argv: list[str], *, env: dict[str, str] | None = None) -> None:
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=TIMEOUT_S, env=env, **native_text_kwargs())
    except FileNotFoundError as exc:
        raise CaptureError(f"{argv[0]} is not available on this machine: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CaptureError(f"the capture backend did not finish within {TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        tail = " / ".join((proc.stderr or proc.stdout or "").strip().splitlines()[-3:])
        raise CaptureError(f"{os.path.basename(argv[0])} exited {proc.returncode}: {tail}")


def _windows_powershell() -> str:
    found = shutil.which("powershell")
    if found:
        return found
    # Windows PowerShell 5.1 ships with the OS; resolving it by path keeps this
    # working when PATH was trimmed (the agent Python environment has no tools on
    # PATH — ffmpeg had to be resolved the same way).
    fallback = os.path.join(
        os.environ.get("SYSTEMROOT", r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    if os.path.isfile(fallback):
        return fallback
    raise CaptureError(
        "Windows PowerShell was not found, and the Windows backend needs it "
        r"(expected at %SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe)"
    )


def _capture_windows(path: str) -> None:
    _run(
        [_windows_powershell(), "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_PS],
        env=dict(os.environ, OSQ_SCREENSHOT_OUT=path),
    )


def _capture_darwin(path: str) -> None:
    # -x silences the shutter sound; no -m, so every display lands in one image.
    # Needs the Screen Recording permission for whatever runs the agent.
    _run(["screencapture", "-x", path])


def png_size(path: str) -> tuple[int, int]:
    """Width/height from the PNG IHDR chunk — no image library needed."""
    with open(path, "rb") as f:
        head = f.read(24)
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        raise CaptureError(f"the capture backend did not write a PNG: {path}")
    width, height = struct.unpack(">II", head[16:24])
    return int(width), int(height)


def capture_screen(path: str) -> tuple[int, int]:
    """Capture every display into ``path`` as PNG; return (width, height)."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)

    if sys.platform == "win32":
        _capture_windows(path)
    elif sys.platform == "darwin":
        _capture_darwin(path)
    else:
        raise CaptureError(
            f"no screen-capture backend for platform '{sys.platform}' yet (add one in plugins/screenshot/capture.py)"
        )

    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise CaptureError(f"the capture backend produced no image at {path}")
    return png_size(path)
