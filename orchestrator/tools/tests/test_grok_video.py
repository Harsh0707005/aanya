"""Hermetic tests for grok_video (HTTP mocked; no live network)."""

from __future__ import annotations

import io
import json
import urllib.error

from orchestrator.tools import grok_video as gv
from orchestrator.tools.registry import registered_names

# Enough of an MP4 for the ftyp magic check (offset 4).
_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isomiso2mp41"


class _Resp:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_error(url: str, code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "err", {}, io.BytesIO(body))


def test_tool_is_registered():
    assert "grok_video" in registered_names()


def test_submit_then_poll_then_done_saves_the_video(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_API_KEY", "test-key")
    monkeypatch.setattr(gv, "_sleep", lambda seconds, cancel_event: True)
    monkeypatch.setattr(gv, "_ffprobe_format", lambda path: ("mov,mp4,m4a,3gp,3g2,mj2", ""))
    monkeypatch.setattr(gv, "_heartbeat", lambda msg: None)
    polls = {"n": 0}
    posted = {}

    def urlopen(req, timeout=60):
        url = req.full_url
        if req.get_method() == "POST":
            posted["body"] = json.loads(req.data.decode())
            posted["auth"] = req.get_header("Authorization")
            return _Resp(json.dumps({"request_id": "req-1"}).encode())
        if url.endswith("/videos/req-1"):
            polls["n"] += 1
            if polls["n"] == 1:
                return _Resp(json.dumps({"status": "pending", "progress": 10}).encode())
            return _Resp(json.dumps({
                "status": "done",
                "model": "grok-imagine-video-1.5",
                "video": {
                    "url": "https://vidgen.x.ai/v.mp4",
                    "duration": 2,
                    "respect_moderation": True,
                },
            }).encode())
        assert url == "https://vidgen.x.ai/v.mp4"
        return _Resp(_MP4)

    monkeypatch.setattr(gv.urllib.request, "urlopen", urlopen)
    out = gv._grok_video(
        "a red balloon",
        duration=2,
        aspect_ratio="16:9",
        resolution="480p",
        output_dir=str(tmp_path),
        poll_interval_seconds=1,
        timeout_seconds=60,
    )
    assert posted["auth"] == "Bearer test-key"
    assert posted["body"]["model"] == "grok-imagine-video-1.5"
    assert posted["body"]["duration"] == 2
    assert posted["body"]["aspect_ratio"] == "16:9"
    assert posted["body"]["resolution"] == "480p"
    assert polls["n"] == 2
    assert "grok-imagine-video-1.5" in out
    assert "ffprobe mov,mp4,m4a,3gp,3g2,mj2" in out
    saved = next(tmp_path.iterdir())
    assert saved.suffix == ".mp4"
    assert saved.read_bytes() == _MP4
    assert saved.read_bytes()[4:8] == b"ftyp"
    assert str(saved.resolve()) in out
    assert f"({len(_MP4)} bytes" in out
    assert saved.is_absolute()


def test_poll_timeout_reports_the_last_status(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_API_KEY", "test-key")
    monkeypatch.setattr(gv, "_heartbeat", lambda msg: None)
    ticks = {"n": 0}

    def monotonic():
        ticks["n"] += 1
        return ticks["n"] * 10_000

    monkeypatch.setattr(gv.time, "monotonic", monotonic)

    def urlopen(req, timeout=60):
        if req.get_method() == "POST":
            return _Resp(json.dumps({"request_id": "req-slow"}).encode())
        return _Resp(json.dumps({"status": "pending", "progress": 1}).encode())

    monkeypatch.setattr(gv.urllib.request, "urlopen", urlopen)
    out = gv._grok_video(
        "a red balloon",
        output_dir=str(tmp_path),
        timeout_seconds=30,
        poll_interval_seconds=5,
    )
    assert out.startswith("error:")
    assert "timed out" in out
    assert "pending" in out
    assert list(tmp_path.iterdir()) == []


def test_not_enabled_passes_the_literal_api_error(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_API_KEY", "test-key")
    literal = (
        '{"error":{"message":"Video generation is not enabled for this team",'
        '"code":"permission_denied"}}'
    )

    def urlopen(req, timeout=60):
        raise _http_error(req.full_url, 403, literal.encode())

    monkeypatch.setattr(gv.urllib.request, "urlopen", urlopen)
    out = gv._grok_video("a red balloon", output_dir=str(tmp_path))
    assert out.startswith("error:")
    assert out.startswith("error: not enabled:")
    assert "Video generation is not enabled for this team" in out
    assert "permission_denied" in out
    assert list(tmp_path.iterdir()) == []


def test_missing_key_does_not_call_the_api(monkeypatch, tmp_path):
    monkeypatch.delenv("GROK_API_KEY", raising=False)

    def urlopen(req, timeout=60):
        raise AssertionError("urlopen should not be called")

    monkeypatch.setattr(gv.urllib.request, "urlopen", urlopen)
    out = gv._grok_video("a red balloon", output_dir=str(tmp_path))
    assert out.startswith("error:")
    assert "GROK_API_KEY" in out
