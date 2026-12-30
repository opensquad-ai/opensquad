"""The screenshot tool: what it captures, what it hands to the model, and whether
the model can see it at all.

A real capture needs a desktop session, so the backend is faked here. What is
asserted is the part of this feature that fails *silently* else:

  * an image that is "taken" but never handed to the model (a tool result is text,
    so this is how a screenshot ends up captured and invisible at the same time);
  * a namespace that is registered but missing from the default tool schema —
    ``tool_filter="high"`` (the product default) is a whitelist, and a namespace
    that is not listed there is uncallable while the plugin's own tests stay green;
  * a declared pip dependency, which for a service-less plugin would never be
    installed (only plugin *services* get ``dependencies.pip`` installed), so the
    tool must work with the standard library alone.
"""

from __future__ import annotations

import json
import struct
import sys
import types
import zlib
from pathlib import Path

import pytest

from opensquad._runner._result_formatter import is_failure_result
from opensquad.plugin_api import Context, get_plugin_meta, get_tool_methods
from opensquad.registry import ToolRegistry
from opensquad.vision_inject import VISION_ACTION, VISION_SOURCE
from plugins.screenshot import capture as capture_mod
from plugins.screenshot import plugin as plugin_mod
from plugins.screenshot.capture import CaptureError
from plugins.screenshot.plugin import ScreenshotPlugin

PLUGIN_JSON = Path(__file__).resolve().parents[1] / "src" / "plugins" / "screenshot" / "plugin.json"


def _png(width: int, height: int) -> bytes:
    """A genuinely valid PNG of the requested size (no image library involved)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


# --------------------------------------------------------------------------
# capture backend
# --------------------------------------------------------------------------


def test_png_size_reads_the_header_without_an_image_library(tmp_path: Path):
    path = tmp_path / "shot.png"
    path.write_bytes(_png(1920, 1080))
    assert capture_mod.png_size(str(path)) == (1920, 1080)


def test_png_size_refuses_a_file_that_is_not_a_png(tmp_path: Path):
    path = tmp_path / "shot.png"
    path.write_bytes(b"this is not a png, but it is 24b+")
    with pytest.raises(CaptureError):
        capture_mod.png_size(str(path))


def test_a_platform_without_a_backend_says_so(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(CaptureError) as exc:
        capture_mod.capture_screen(str(tmp_path / "shot.png"))
    assert "linux" in str(exc.value)


def test_a_backend_that_writes_nothing_is_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Silence is not success: no file (or an empty one) must fail loudly."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(capture_mod, "_capture_windows", lambda path: None)
    with pytest.raises(CaptureError) as exc:
        capture_mod.capture_screen(str(tmp_path / "shot.png"))
    assert "no image" in str(exc.value)


def test_a_failing_backend_reports_its_own_stderr(tmp_path: Path):
    with pytest.raises(CaptureError) as exc:
        capture_mod._run([sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"])
    message = str(exc.value)
    assert "exited 3" in message
    assert "boom" in message


# --------------------------------------------------------------------------
# the tool
# --------------------------------------------------------------------------


class _Recorder:
    """Stands in for the event pipeline; records what the tool pushed."""

    def __init__(self) -> None:
        self.events: list[dict] = []

    def push_nowait(self, **kwargs) -> None:
        self.events.append(kwargs)


@pytest.fixture
def shot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A plugin whose capture backend writes a real 800x600 PNG."""
    context = Context(
        agent_id="agent-1",
        project_root=str(tmp_path),
        data_dir=str(tmp_path / "data" / "plugins" / "screenshot"),
    )
    plugin = ScreenshotPlugin(context)

    def fake_capture_screen(path: str) -> tuple[int, int]:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_png(800, 600))
        return (800, 600)

    monkeypatch.setattr(plugin_mod, "capture_screen", fake_capture_screen)

    recorder = _Recorder()
    import opensquad.event_pipeline as pipeline_mod

    monkeypatch.setattr(pipeline_mod, "event_pipeline", recorder, raising=False)
    return plugin, recorder


def test_capture_saves_a_png_and_queues_it_for_the_model(shot):
    plugin, recorder = shot
    result = plugin.capture()

    assert result["status"] == "success"
    path = Path(result["image_path"])
    assert path.is_file() and path.suffix == ".png"
    assert capture_mod.png_size(str(path)) == (800, 600)
    assert "800x600" in result["message"]
    assert str(path) in result["message"]

    # The pixels must travel the same pipe the vision plugin uses; without this
    # the model is told about an image it never receives.
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event["source"] == VISION_SOURCE
    assert event["metadata"]["action"] == VISION_ACTION
    assert event["metadata"]["image_paths"] == [str(path)]


def test_capture_failure_is_reported_as_a_failure(shot, monkeypatch: pytest.MonkeyPatch):
    plugin, _ = shot

    def boom(path: str) -> tuple[int, int]:
        raise CaptureError("no screen-capture backend for platform 'linux' yet")

    monkeypatch.setattr(plugin_mod, "capture_screen", boom)
    result = plugin.capture()

    assert result["status"] == "error"
    # The turn loop treats a result as failure only if it says so — otherwise the
    # model reads "captured" and keeps going.
    assert is_failure_result(result) is True
    assert "linux" in result["message"]
    assert result["hint"]


def test_a_failed_queue_is_not_reported_as_visible(shot, monkeypatch: pytest.MonkeyPatch):
    """Captured but unqueueable must not read as "look at the image"."""
    plugin, _ = shot
    import opensquad.event_pipeline as pipeline_mod

    monkeypatch.delattr(pipeline_mod, "event_pipeline", raising=False)
    result = plugin.capture()

    assert result["status"] == "success"
    assert Path(result["image_path"]).is_file()
    assert "cannot see it" in result["message"]
    assert "queued=False" in result["detail"]


# --------------------------------------------------------------------------
# reachability from the model
# --------------------------------------------------------------------------


def test_the_namespace_survives_the_default_tool_filter():
    """Drift guard for the whitelist in ``ToolRegistry.generate_openai_tools``.

    The product default is ``tool_filter="high"``, which intersects the registered
    namespaces with HIGH/MEDIUM_FREQ_NAMESPACES. A namespace missing from both is
    registered and callable by nothing.
    """
    registry = ToolRegistry()
    registry.register(types.SimpleNamespace(capture=lambda: None), "screenshot", level="extended")
    names = {tool["function"]["name"] for tool in registry.generate_openai_tools("high")}
    assert "screenshot__capture" in names


def test_the_tool_is_auto_registered_and_dependency_free():
    """Half of the reachability contract: the plugin loads for every agent and
    needs nothing installed. The other half is the filter test above."""
    meta = get_plugin_meta(ScreenshotPlugin)
    assert meta["dependencies"]["pip"] == []

    methods = get_tool_methods(ScreenshotPlugin(Context()))
    assert [m["meta"]["name"] for m in methods] == ["screenshot"]
    assert [m["meta"]["auto_register"] for m in methods] == [True]

    # The launcher reads plugin.json, not the decorator: the committed manifest
    # must agree, or the plugin is never loaded for an agent that does not list it.
    manifest = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))
    assert manifest["tools"] == [
        {
            "name": "screenshot",
            "module": "plugin_api",
            "level": "extended",
            "auto_register": True,
            "requires_agent_id": False,
        }
    ]
    assert manifest["enabled"] is True
