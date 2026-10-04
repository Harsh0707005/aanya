"""Hermetic tests for grok_image (HTTP mocked; no live network)."""

from __future__ import annotations

import base64
import io
import json
import urllib.error

from orchestrator.tools import grok_image as gi
from orchestrator.tools.registry import registered_names

# 1x1 PNG.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_PNG_B64 = base64.b64encode(_PNG).decode("ascii")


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
    assert "grok_image" in registered_names()


def test_missing_key_does_not_call_the_api(monkeypatch, tmp_path):
    monkeypatch.delenv("GROK_API_KEY", raising=False)

    def urlopen(req, timeout=30):
        raise AssertionError("urlopen should not be called")

    monkeypatch.setattr(gi.urllib.request, "urlopen", urlopen)
    out = gi._grok_image("a red square", output_dir=str(tmp_path))
    assert out.startswith("error:")
    assert "GROK_API_KEY" in out
    assert list(tmp_path.iterdir()) == []


def test_success_saves_a_real_png(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_API_KEY", "test-key")
    seen = {}

    def urlopen(req, timeout=30):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data.decode())
        payload = {
            "model": "grok-imagine-image-2.0",
            "data": [{"b64_json": _PNG_B64, "mime_type": "image/png"}],
        }
        return _Resp(json.dumps(payload).encode())

    monkeypatch.setattr(gi.urllib.request, "urlopen", urlopen)
    out = gi._grok_image(
        "a red square",
        n=1,
        aspect_ratio="1:1",
        resolution="1k",
        quality="low",
        output_dir=str(tmp_path),
    )
    assert seen["url"] == gi._API_URL
    assert seen["auth"] == "Bearer test-key"
    assert seen["body"]["response_format"] == "b64_json"
    assert seen["body"]["model"] == "grok-imagine-image-2.0"
    assert seen["body"]["quality"] == "low"
    assert "grok-imagine-image-2.0" in out
    assert "Generated 1 image" in out
    files = list(tmp_path.iterdir())
    assert len(files) == 1
    path = files[0]
    assert path.suffix == ".png"
    assert path.read_bytes() == _PNG
    assert path.read_bytes().startswith(b"\x89PNG")
    assert str(path.resolve()) in out
    assert f"({len(_PNG)} bytes)" in out
    assert path.is_absolute()


def test_api_error_is_surfaced_and_nothing_is_saved(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_API_KEY", "test-key")

    def urlopen(req, timeout=30):
        body = b'{"error":{"message":"content moderated","code":"invalid_argument"}}'
        raise _http_error(req.full_url, 400, body)

    monkeypatch.setattr(gi.urllib.request, "urlopen", urlopen)
    out = gi._grok_image("blocked", output_dir=str(tmp_path))
    assert out.startswith("error:")
    assert "content moderated" in out
    assert "400" in out
    assert list(tmp_path.iterdir()) == []


def test_b64_rejection_downloads_the_temporary_url(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_API_KEY", "test-key")
    posts = []

    def urlopen(req, timeout=30):
        if req.get_method() == "POST":
            body = json.loads(req.data.decode())
            posts.append(body["response_format"])
            if body["response_format"] == "b64_json":
                raise _http_error(
                    req.full_url,
                    400,
                    b'{"error":{"message":"response_format b64_json is not supported"}}',
                )
            payload = {
                "data": [{"url": "https://cdn.example/img.png"}],
                "model": "grok-imagine-image-2.0",
            }
            return _Resp(json.dumps(payload).encode())
        assert req.full_url == "https://cdn.example/img.png"
        return _Resp(_PNG)

    monkeypatch.setattr(gi.urllib.request, "urlopen", urlopen)
    out = gi._grok_image("a red square", output_dir=str(tmp_path))
    assert posts == ["b64_json", "url"]
    assert "via temporary URL" in out
    saved = next(tmp_path.iterdir())
    assert saved.read_bytes() == _PNG


def test_n_is_clamped_to_the_api_range(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_API_KEY", "test-key")
    seen = {}

    def urlopen(req, timeout=30):
        seen["n"] = json.loads(req.data.decode())["n"]
        payload = {"data": [{"b64_json": _PNG_B64}]}
        return _Resp(json.dumps(payload).encode())

    monkeypatch.setattr(gi.urllib.request, "urlopen", urlopen)
    out = gi._grok_image("a red square", n=20, output_dir=str(tmp_path))
    assert seen["n"] == 10
    assert "clamped from 20 to 10" in out


def test_invalid_aspect_ratio_does_not_call_the_api(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_API_KEY", "test-key")

    def urlopen(req, timeout=30):
        raise AssertionError("urlopen should not be called")

    monkeypatch.setattr(gi.urllib.request, "urlopen", urlopen)
    out = gi._grok_image("x", aspect_ratio="7:1", output_dir=str(tmp_path))
    assert out.startswith("error:")
    assert "aspect_ratio" in out
