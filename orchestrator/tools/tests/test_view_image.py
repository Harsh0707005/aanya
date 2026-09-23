"""Hermetic tests for view_image — ffmpeg/sips run for real on tiny generated
files; the vision model is faked."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import zlib

import pytest

from orchestrator.tools import registry
from orchestrator.tools import view_image as vi


def _png(path, w=8, h=8):
    raw = b"".join(b"\x00" + bytes([200, 30, 30]) * w for _ in range(h))

    def ch(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                     + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b""))


@pytest.fixture
def fake_vision(monkeypatch):
    seen = []

    def analyze(b64, question, context=None):
        seen.append({"len": len(b64), "question": question, "context": context})
        return "fake answer"
    monkeypatch.setattr(vi, "analyze", analyze)
    return seen


def test_still_image_goes_through_vision(tmp_path, fake_vision):
    p = tmp_path / "pic.png"; _png(p)
    out = vi._view_image(str(p), "what colour?")
    assert out == "fake answer"
    assert fake_vision[0]["len"] > 0 and "pic.png" in fake_vision[0]["context"]
    assert fake_vision[0]["question"] == "what colour?"


def test_default_question_asks_for_verbatim_text(tmp_path, fake_vision):
    p = tmp_path / "pic.png"; _png(p)
    vi._view_image(str(p))
    assert "verbatim" in fake_vision[0]["question"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_video_frames_are_extracted_per_timestamp(tmp_path, fake_vision):
    p = tmp_path / "pic.png"; _png(p, 16, 16)
    v = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", str(p), "-t", "2",
                    "-pix_fmt", "yuv420p", str(v)], check=True)
    out = vi._view_image(str(v), "count", at_seconds=[0.5, 1.5])
    assert out.count("[frame at") == 2 and len(fake_vision) == 2
    assert "1.50s" in fake_vision[1]["context"]
    assert vi._view_image(str(v), at_seconds=99).startswith("error: timestamps [99.0] are outside")
    assert vi._view_image(str(v), at_seconds=list(range(9))).startswith("error: at most 8")


def test_errors_are_strings(tmp_path):
    assert vi._view_image("/definitely/not/here.png").startswith("error: no such file")
    (tmp_path / "x.xyz").write_bytes(b"hi")
    assert vi._view_image(str(tmp_path / "x.xyz")).startswith("error: unsupported file type")


def test_registered():
    assert "view_image" in registry.registered_names()
    schema = [s for s in registry.all_schemas() if s["name"] == "view_image"][0]
    assert schema["parameters"]["required"] == ["path"]


def test_vision_fallback_retries_after_error(tmp_path, monkeypatch):
    """When the first provider returns an error: string, try the next candidate."""
    p = tmp_path / "pic.png"
    _png(p)
    # Skip reading the real repo .env so the candidate list is deterministic.
    monkeypatch.setattr(vi, "_ensure_vision_env", lambda: None)
    monkeypatch.setenv("VISION_PROVIDER", "claude")

    calls: list[str] = []

    def analyze(b64, question, context=None):
        provider = os.environ.get("VISION_PROVIDER", "")
        calls.append(provider)
        if provider == "claude":
            return "error: no credits remaining"
        return f"ok via {provider}"

    monkeypatch.setattr(vi, "analyze", analyze)
    out = vi._view_image(str(p), "what?")
    assert out == "ok via openai"
    assert calls == ["claude", "openai"]


def test_vision_fallback_does_not_retry_on_success(tmp_path, monkeypatch):
    """A successful first analyze() must not try another provider."""
    p = tmp_path / "pic.png"
    _png(p)
    monkeypatch.setattr(vi, "_ensure_vision_env", lambda: None)
    monkeypatch.setenv("VISION_PROVIDER", "claude")

    calls: list[str] = []

    def analyze(b64, question, context=None):
        calls.append(os.environ.get("VISION_PROVIDER", ""))
        return "first try worked"

    monkeypatch.setattr(vi, "analyze", analyze)
    out = vi._view_image(str(p), "what?")
    assert out == "first try worked"
    assert calls == ["claude"]
