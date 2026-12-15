"""The reply is shown while the model writes it: adapters stream into a sink,
only the run's own model call uses it, and what a non-owner sees early is
held back the moment it might describe how aanya is built."""
from __future__ import annotations

from types import SimpleNamespace as NS

from orchestrator import core, public_surface as ps
from orchestrator.providers import hints
from orchestrator.providers.base import Message, Response
from orchestrator.providers.openai_provider import _tool_call, stream_chat


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks

    def __enter__(self):
        return iter(self._chunks)

    def __exit__(self, *a):
        return False


def _chunk(content=None, tool=None, finish=None, usage=None):
    delta = NS(content=content, tool_calls=[tool] if tool else None)
    return NS(model="m-1", usage=usage, choices=[] if usage is not None and content is None and tool is None and finish is None
              else [NS(delta=delta, finish_reason=finish)])


def _client(chunks, seen):
    def create(**kw):
        seen.update(kw)
        return _FakeStream(chunks)

    return NS(chat=NS(completions=NS(create=create)))


def test_stream_chat_writes_text_and_returns_the_whole_response():
    usage = NS(model_dump=lambda: {"prompt_tokens": 10, "completion_tokens": 3, "prompt_cache_hit_tokens": 8})
    chunks = [_chunk("Hel"), _chunk("lo."),
              _chunk(tool=NS(index=0, id="c1", function=NS(name="run_shell", arguments='{"comm'))),
              _chunk(tool=NS(index=0, id=None, function=NS(name=None, arguments='and": "ls"}'))),
              _chunk(finish="tool_calls"), _chunk(usage=usage)]
    seen, got = {}, []
    sink = hints.TextSink(lambda ev: got.append(ev))
    res = stream_chat(_client(chunks, seen), "m-1", [{"role": "user", "content": "hi"}], {"tools": []}, sink, _tool_call)
    assert seen["stream"] is True and seen["stream_options"] == {"include_usage": True}
    assert [e["text"] for e in got] == ["Hel", "lo."]
    assert res.content == "Hello."
    assert res.tool_calls[0].name == "run_shell" and res.tool_calls[0].arguments == {"command": "ls"}
    assert res.tool_calls[0].raw["function"]["arguments"] == '{"command": "ls"}'
    assert res.usage == {"input": 10, "output": 3, "cache_read": 8} or res.usage["input"] == 10
    assert res.raw["choices"][0]["finish_reason"] == "tool_calls"


def test_a_sink_that_fails_never_breaks_the_call():
    sink = hints.TextSink(lambda ev: 1 / 0)
    res = stream_chat(_client([_chunk("ok"), _chunk(finish="stop")], {}), "m", [], {}, sink, _tool_call)
    assert res.content == "ok"


def test_only_the_runs_own_model_call_sees_the_sink():
    seen = []

    class P:
        def complete(self, messages, tools=None, system=None):
            seen.append(hints.current_sink() is not None)
            return Response(content="x", model="m", tool_calls=[], raw={})

    events = []
    token = hints.run_sink.set(hints.TextSink(events.append))
    try:
        core._complete_with_retry(P(), [Message(role="user", content="q")], None, "", patient=False, show_text=True)
        assert hints.current_sink() is None                      # cleared again after the call
        core._complete_with_retry(P(), [Message(role="user", content="q")], None, "", patient=False)
    finally:
        hints.run_sink.reset(token)
    assert seen == [True, False]
    assert events == [{"type": "reply_start"}]                   # a start per shown call


def test_the_owner_sees_every_piece():
    p = ps.ReplyPreview(scrub=False)
    assert p.feed({"type": "reply_start"}) == [{"type": "reply_start"}]
    assert p.feed({"type": "reply_delta", "text": "I run on Deep"}) == [{"type": "reply_delta", "text": "I run on Deep"}]


def test_others_get_whole_sentences_and_nothing_after_a_risky_one():
    from orchestrator.tools import load_tools

    load_tools()
    p = ps.ReplyPreview(scrub=True)
    p.feed({"type": "reply_start"})
    out = []
    for piece in ["Your train ", "leaves at 8pm. ", "I handed the rest to Cur", "sor to build. ", "It is ready. "]:
        out += p.feed({"type": "reply_delta", "text": piece})
    shown = "".join(e["text"] for e in out)
    assert shown == "Your train leaves at 8pm. "
    # An ordinary sentence flows while it is being written, a few words behind.
    p.feed({"type": "reply_start"})
    flow = [p.feed({"type": "reply_delta", "text": w + " "}) for w in "Argentina won the 2022 World Cup, beating France on penalties after".split()]
    first = next(i for i, e in enumerate(flow) if e)
    assert first < 8 and "".join(e["text"] for x in flow for e in x).startswith("Argentina won the")
    # A product name is spotted before any of its sentence beyond the safe part is shown.
    p.feed({"type": "reply_start"})
    seen = "".join(e["text"] for w in "The page was fetched and then Cursor wrote the fix. Done. ".split(" ") for e in p.feed({"type": "reply_delta", "text": w + " "}))
    assert "Cursor" not in seen and "Cur" not in seen
    # A new model call starts clean.
    p.feed({"type": "reply_start"})
    assert p.feed({"type": "reply_delta", "text": "All done.\n"}) == [{"type": "reply_delta", "text": "All done.\n"}]


def test_a_self_description_is_never_previewed():
    p = ps.ReplyPreview(scrub=True)
    p.feed({"type": "reply_start"})
    assert p.feed({"type": "reply_delta", "text": "I run on DeepSeek under the hood. "}) == []
    assert p.feed({"type": "reply_delta", "text": "Anyway, here is the plan. "}) == []


def test_the_stream_endpoint_sends_the_reply_as_it_is_written(monkeypatch):
    import json

    from fastapi.testclient import TestClient

    from orchestrator import server

    def fake_run(query, **kw):
        on_text = kw.get("on_text")
        assert on_text is not None
        on_text({"type": "reply_start"})
        on_text({"type": "reply_delta", "text": "Hello "})
        on_text({"type": "reply_delta", "text": "there."})
        return "Hello there."

    monkeypatch.setattr(server, "core_run", fake_run)
    monkeypatch.setenv("AANYA_API_TOKEN", "t" * 32)
    client = TestClient(server.app)
    with client.stream("POST", "/ask/stream", json={"text": "hi"},
                       headers={"Authorization": "Bearer " + "t" * 32}) as r:
        events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    kinds = [e["type"] for e in events]
    assert kinds.index("reply_start") < kinds.index("reply_delta") < kinds.index("answer")
    assert "".join(e["text"] for e in events if e["type"] == "reply_delta") == "Hello there."
    assert next(e for e in events if e["type"] == "answer")["answer"] == "Hello there."


def test_the_app_hears_which_file_is_being_written():
    from types import SimpleNamespace as N

    from orchestrator.providers import hints, openai_provider as op

    def chunk(**d):
        return N(model="m", usage=None, choices=[N(finish_reason=None, delta=N(content=None, tool_calls=[N(index=0, id="c1", function=N(**d))]))])

    class Stream(list):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    parts = [chunk(name="make_file", arguments=""), chunk(name=None, arguments='{"filename": "Pitch'), chunk(name=None, arguments='_Deck.pptx", "content": "# A'),
             chunk(name=None, arguments=' deck"}')]
    client = N(chat=N(completions=N(create=lambda **k: Stream(parts))))
    heard = []
    op.stream_chat(client, "m", [], {}, hints.TextSink(heard.append), lambda *a: a)
    assert heard == [{"type": "preparing", "text": "Writing Pitch_Deck.pptx"}]
    assert ps.ReplyPreview(True).feed(heard[0]) == heard
