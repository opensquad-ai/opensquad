"""群聊 /api/upload 的媒体白名单 —— 手机拍的视频（.mov）必须能发出去。

2026-10-31 反馈「群聊手机端无法发送视频文件」。实机复现：iOS 相机默认录
`.mov`（`video/quicktime`），而 `/upload` 的白名单只有 `video/mp4`、`video/webm`
→ 415 `File type not allowed`；前端把失败画成一个不会解释原因的红色 chip，
用户只看到"发不出去"。同一份白名单也把 3gpp / x-m4v / mkv / avi / mpeg / ogg
挡在外面。

这里锁三件事：
  R1 手机常见视频 MIME 全部放行，并落成 `type: "video"`；
  R2 图片 / mp4 仍按原样工作（不是把白名单改成"全部放行"）；
  R3 危险的 `text/html` 依然被拒绝（SEC-7 的本意不能为了放开视频丢掉）。
"""

from __future__ import annotations

import asyncio
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers, UploadFile

_BACKEND_DIR = Path(__file__).resolve().parents[1] / "src" / "opensquad" / "gateway" / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from opensquad.gateway.backend.app import api as gw  # noqa: E402


def _upload(tmp_path, monkeypatch, filename: str, content_type: str, payload: bytes = b"0123456789"):
    monkeypatch.setattr(gw, "UPLOAD_DIR", str(tmp_path))
    file = UploadFile(
        file=BytesIO(payload),
        filename=filename,
        headers=Headers({"content-type": content_type}),
    )
    return asyncio.run(gw.upload_file(file=file, folder_path=None, current_user=SimpleNamespace(id="7")))


@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("clip.mov", "video/quicktime"),  # iPhone default
        ("clip.3gp", "video/3gpp"),  # Android low-end
        ("clip.m4v", "video/x-m4v"),
        ("clip.mkv", "video/x-matroska"),
        ("clip.avi", "video/x-msvideo"),
        ("clip.mpeg", "video/mpeg"),
        ("clip.ogv", "video/ogg"),
        ("clip.mp4", "video/mp4"),
        ("clip.webm", "video/webm"),
    ],
)
def test_phone_videos_are_accepted(tmp_path, monkeypatch, filename, content_type):
    res = _upload(tmp_path, monkeypatch, filename, content_type)
    assert res["type"] == "video"
    assert res["url"].endswith(Path(filename).suffix)


def test_images_and_mp4_keep_working(tmp_path, monkeypatch):
    img = _upload(tmp_path, monkeypatch, "shot.png", "image/png")
    assert img["type"] == "image"
    video = _upload(tmp_path, monkeypatch, "clip.mp4", "video/mp4")
    assert video["type"] == "video"


def test_html_is_still_rejected(tmp_path, monkeypatch):
    with pytest.raises(HTTPException) as err:
        _upload(tmp_path, monkeypatch, "evil.html", "text/html")
    assert err.value.status_code == 415
