"""Pictures: made or changed in one call, only from the person's own files, capped per day."""
import base64
from types import SimpleNamespace as N

import pytest

from orchestrator import user_workspace
from orchestrator.tools import make_image as mi
from orchestrator.tools import policy, registry

PNG = b"\x89PNG\r\n\x1a\nxx"


@pytest.fixture
def service(monkeypatch, tmp_path):
    calls = []

    def answer(**k):
        calls.append(k)
        return N(data=[N(b64_json=base64.b64encode(PNG).decode())] * k["n"], usage=N(output_tokens=824, input_tokens=45))

    import openai
    monkeypatch.setattr(openai, "OpenAI", lambda **k: N(images=N(generate=answer, edit=answer)))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(user_workspace, "confined", lambda *a: True)
    monkeypatch.setattr(user_workspace, "root", lambda *a: tmp_path)
    mi._made.clear()
    return calls


def test_makes_a_picture_in_their_folder(service, tmp_path):
    out = mi._make_image("a red kite", shape="tall", filename="kite")
    assert (tmp_path / "out" / "kite.png").read_bytes() == PNG and str(tmp_path / "out" / "kite.png") in out
    assert service[0]["size"] == "1024x1536" and "image" not in service[0]


def test_changes_their_photo_but_never_reads_outside_their_folder(service, tmp_path):
    (tmp_path / "files").mkdir(exist_ok=True)
    (tmp_path / "files" / "me.jpg").write_bytes(PNG)
    assert "Made and shown" in mi._make_image("cartoon", images=["files/me.jpg"])
    assert service[0]["image"]
    assert mi._make_image("x", images=["/etc/passwd"]).startswith("error")
    assert len(service) == 1


def test_daily_cap(service, monkeypatch):
    monkeypatch.setenv("AANYA_IMAGES_PER_DAY", "3")
    assert "Made" in mi._make_image("a", count=3)
    assert "tomorrow" in mi._make_image("b")
    assert len(service) == 1


def test_everyone_may_use_it_and_it_shows_in_chat():
    assert policy.classify(N(name="make_image", runs_on="server")) == policy.PLATFORM
    assert registry.media_output("make_image")


def test_refusals_are_explained():
    assert "content rules" in mi._why(Exception("rejected by moderation system"))
    assert "not available" in mi._why(Exception("insufficient_quota"))


def test_no_cap_by_default(service, monkeypatch):
    monkeypatch.delenv("AANYA_IMAGES_PER_DAY", raising=False)
    for _ in range(10):
        assert "Made" in mi._make_image("a", count=4)
