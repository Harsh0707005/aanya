"""Drawings are made by helpers while the reply streams (orchestrator/diagrams.py)."""
import threading
import time

from orchestrator import diagrams as dg

BLOCK1 = "```draw\nflow\nA request is checked then answered.\n```"
BLOCK2 = "```draw\nchart\nbar of sales: Q1 12, Q2 18\n```"


def _fake(delay=0.0, fail=()):
    calls = []

    def gen(kind, brief):
        calls.append((kind, brief))
        time.sleep(delay)
        if kind in fail:
            return None
        return f"```{kind}\nX --> Y\n```"
    return gen, calls


def test_parse_block_reads_the_kind_and_the_description():
    assert dg.parse_block("flow\nsteps here") == ("flow", "steps here")
    assert dg.parse_block("sequence\na\nb") == ("sequence", "a\nb")
    assert dg.parse_block("chart: sales by month") == ("chart", "sales by month")
    assert dg.parse_block("no kind named") == ("flow", "no kind named")


def test_clean_accepts_a_fenced_answer_and_refuses_nonsense():
    assert dg._clean("flow", "```flow\nA --> B\n```") == "```flow\nA --> B\n```"
    assert dg._clean("flow", "NONE") is None
    assert dg._clean("sequence", "just words") is None
    assert dg._clean("chart", "Q1: 4") == "```chart\nQ1: 4\n```"


def test_a_drawing_starts_the_moment_its_block_is_complete_and_runs_alongside_the_reply(monkeypatch):
    gen, calls = _fake(delay=0.3)
    monkeypatch.setattr(dg, "generate", gen)
    events = []
    sc = dg.Scanner(events.append)
    sc.on_event({"type": "reply_start"})
    for piece in ["Intro.\n", BLOCK1[:12], BLOCK1[12:], "\nMore text.\n", BLOCK2, "\nEnd."]:
        sc.on_event({"type": "reply_delta", "text": piece})
    for _ in range(50):
        if len(calls) == 2:
            break
        time.sleep(0.01)
    assert len(calls) == 2                       # both started during the stream
    t0 = time.time() - 0.05
    deadline = t0 + 3
    while len([e for e in events if e["type"] == "diagram"]) < 2 and time.time() < deadline:
        time.sleep(0.02)
    diagrams = [e for e in events if e["type"] == "diagram"]
    assert sorted(e["index"] for e in diagrams) == [0, 1]
    assert time.time() - t0 < 0.55               # in parallel, not one after the other
    assert all(e.get("markdown", "").startswith("```") for e in diagrams)
    assert any(e["type"] == "reply_delta" for e in events)   # text still passes through


def test_a_failed_drawing_is_reported_and_dropped_from_the_final_reply(monkeypatch):
    gen, _ = _fake(fail=("chart",))
    monkeypatch.setattr(dg, "generate", gen)
    events = []
    sc = dg.Scanner(events.append)
    sc.on_event({"type": "reply_start"})
    text = f"A.\n{BLOCK1}\nB.\n{BLOCK2}\nC."
    sc.on_event({"type": "reply_delta", "text": text})
    final = sc.finalize(text)
    assert "```flow" in final and "chart" not in final and "draw" not in final
    assert "A." in final and "B." in final and "C." in final
    time.sleep(0.2)
    failed = [e for e in events if e["type"] == "diagram" and e.get("failed")]
    assert [e["index"] for e in failed] == [1]


def test_without_streaming_the_finished_reply_still_gets_its_drawings(monkeypatch):
    gen, calls = _fake(delay=0.2)
    monkeypatch.setattr(dg, "generate", gen)
    t0 = time.time()
    out = dg.finalize_current(f"x\n{BLOCK1}\ny\n{BLOCK2}\nz")
    assert "```flow" in out and "```chart" in out and "```draw" not in out
    assert len(calls) == 2 and time.time() - t0 < 0.45     # still made side by side


def test_a_spoken_reply_never_carries_a_drawing(monkeypatch):
    gen, calls = _fake()
    monkeypatch.setattr(dg, "generate", gen)
    out = dg.finalize_current(f"Here.\n{BLOCK1}\nDone.", voice=True)
    assert "draw" not in out and "```" not in out and not calls


def test_a_reply_start_forgets_the_previous_step(monkeypatch):
    gen, calls = _fake()
    monkeypatch.setattr(dg, "generate", gen)
    sc = dg.Scanner(None)
    sc.on_event({"type": "reply_start"})
    sc.on_event({"type": "reply_delta", "text": BLOCK1})
    sc.on_event({"type": "reply_start"})
    assert sc.jobs == []


def test_reply_preview_passes_diagram_events_through():
    from orchestrator import public_surface
    ev = {"type": "diagram", "index": 0, "markdown": "```flow\nA-->B\n```"}
    assert public_surface.ReplyPreview(True).feed(ev) == [ev]
    assert public_surface.ReplyPreview(False).feed(ev) == [ev]
