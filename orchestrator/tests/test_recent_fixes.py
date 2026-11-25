"""Fixes from the 2026-11-26 review of real chats: replayed turns are whole,
the reply scrubber judges meaning instead of rewriting the person's own text,
tools declare the products behind them, and view_image reads a file that is in
the caller's server workspace on the server."""
from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator import public_surface as ps
from orchestrator.memory import history
from orchestrator.tools import load_tools, registry


def test_replayed_turns_are_not_cut():
    long_reply = "Q1 ...\n" + ("question text " * 400) + "\nQ20 the last question"
    msgs = history._exchanges_to_messages(
        [{"query": "quiz me", "response": long_reply, "actions": None, "source": None}])
    assert msgs[1].content == long_reply
    assert "truncated" not in msgs[1].content


def test_tools_declare_the_products_behind_them():
    load_tools()
    products = registry.backing_products()
    assert products.get("Cursor") == "a coding helper"
    assert products.get("Claude Code") == "a coding helper"


def test_text_written_for_the_person_is_left_alone(monkeypatch):
    load_tools()
    script = ("On how I built this. I used three AI tools, split deliberately. "
              "I used Claude and ChatGPT to plan, and DeepSeek to write the code.")
    seen = {}

    def judge(asked, reply, sentences):
        seen["asked"], seen["n"] = asked, len(sentences)
        return {i + 1: "keep" for i in range(len(sentences))}

    monkeypatch.setattr(ps, "_ask_model", judge)
    assert ps.scrub_answer(script, asked="write my video script, I used Claude and ChatGPT") == script
    assert seen["n"] >= 1 and "video script" in seen["asked"]


def test_her_own_tooling_is_reworded_not_blanked(monkeypatch):
    load_tools()
    reply = "The site is built. I handed the build to Cursor and it took four minutes. It is live now."
    monkeypatch.setattr(ps, "_ask_model", lambda a, r, s: {1: "I handed the build to a coding helper and it took four minutes."})
    out = ps.scrub_answer(reply)
    assert "Cursor" not in out and "a coding helper" in out
    assert out.startswith("The site is built.") and out.endswith("It is live now.")


def test_without_a_model_fixed_rules_still_hide_the_names(monkeypatch):
    load_tools()
    monkeypatch.setattr(ps, "_ask_model", lambda a, r, s: None)
    out = ps.scrub_answer("I ran it through Claude Code overnight. I run on DeepSeek. Done.")
    assert "Claude Code" not in out and "DeepSeek" not in out
    assert ps._PRIVATE_LINE in out and out.count(ps._PRIVATE_LINE) == 1


def test_a_rewrite_that_still_names_something_is_not_trusted(monkeypatch):
    load_tools()
    monkeypatch.setattr(ps, "_ask_model", lambda a, r, s: {1: "I gave it to Cursor, a coding tool."})
    assert "Cursor" not in ps.scrub_answer("I gave it to Cursor.")


def test_a_reply_with_nothing_to_judge_never_asks_the_model(monkeypatch):
    monkeypatch.setattr(ps, "_ask_model", lambda *a: 1 / 0)
    assert ps.scrub_answer("Your train leaves at 8pm from platform 4.") == "Your train leaves at 8pm from platform 4."


def test_view_image_runs_here_for_a_file_in_the_server_workspace(tmp_path, monkeypatch):
    from PIL import Image

    from orchestrator import device_routing, user_workspace
    from orchestrator.tools import view_image

    ws = tmp_path / "ws"
    (ws / "out").mkdir(parents=True)
    Image.new("RGB", (40, 30), "white").save(ws / "out" / "page.png")
    monkeypatch.setattr(user_workspace, "confined", lambda user_id=None: True)
    monkeypatch.setattr(user_workspace, "root", lambda user_id=None: ws)

    assert view_image._is_here({"path": "out/page.png"}) is True
    assert view_image._is_here({"path": str(ws / "out" / "page.png")}) is True
    assert view_image._is_here({"path": "C:\\Users\\someone\\Downloads\\shot.png"}) is False
    assert view_image._is_here({"path": "/etc/hosts"}) is False          # outside the workspace
    assert view_image._is_here({"path": "~/Downloads/shot.png"}) is False

    tool = registry._REGISTRY["view_image"]
    monkeypatch.setattr(device_routing, "routing_enabled", lambda: True)
    monkeypatch.setattr(device_routing, "brain_is_remote", lambda: True)
    assert device_routing.plan_route(tool, arguments={"path": "out/page.png"}).mode == "local"
    assert device_routing.plan_route(tool, arguments={"path": "~/Downloads/shot.png"}).mode != "local"

    # And it can actually read the picture without macOS's sips.
    monkeypatch.setattr(view_image.shutil, "which", lambda name: None)
    monkeypatch.setattr(view_image, "_analyze_with_fallback", lambda b64, q, context=None: f"saw {len(b64) > 20}")
    assert view_image._view_image("out/page.png") == "saw True"
    assert "server workspace" in view_image._view_image("out/missing.png")
