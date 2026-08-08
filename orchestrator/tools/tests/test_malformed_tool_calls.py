"""A tool call the model malformed must not kill the task.

Real failure: a background task died immediately with
`Extra data: line 1 column 946 (char 945)` — a raw json.JSONDecodeError from
the provider adapter, naming neither the tool nor the problem. The chain was
`json.loads(tc.function.arguments)` raising, propagating out of core.run, and
tasks/runner marking the whole task FAILED.

A malformed call is the model's mistake and it can fix it if told. So the
adapter never raises: it either recovers the intended payload, or hands the
raw text back so the loop can return an ordinary tool error.
"""

from orchestrator import core
from orchestrator.providers.base import Message, Response, ToolCall
from orchestrator.providers.openai_provider import parse_tool_arguments


# ------------------------------------------------------------ parsing

def test_extra_data_is_recovered():
    """The observed failure: valid JSON followed by more content."""
    args, bad = parse_tool_arguments('{"command": "echo hi"}{"stray": 1}')
    assert bad is None
    assert args == {"command": "echo hi"}


def test_trailing_junk_is_recovered():
    args, bad = parse_tool_arguments('{"a": 1}   and then some prose')
    assert bad is None and args == {"a": 1}


def test_clean_json_is_unaffected():
    args, bad = parse_tool_arguments('{"a": 1, "b": "two"}')
    assert bad is None and args == {"a": 1, "b": "two"}


def test_empty_arguments_are_an_empty_dict():
    for empty in ("", None):
        args, bad = parse_tool_arguments(empty)
        assert args == {} and bad is None


def test_unrecoverable_garbage_is_flagged_not_raised():
    args, bad = parse_tool_arguments("not json at all")
    assert args == {}
    assert bad == "not json at all"


def test_valid_json_that_is_not_a_dict_is_flagged():
    """"5" and "null" parse fine but are not arguments."""
    for text in ('"just a string"', "5", "null", "[1, 2]"):
        args, bad = parse_tool_arguments(text)
        assert args == {} and bad == text, text


def test_parsing_never_raises_on_anything():
    for text in ("{", "}{", '{"a":', "\x00\x01", "{'single': 'quotes'}"):
        parse_tool_arguments(text)  # must not raise


# ------------------------------------------------------------ the loop

def test_a_malformed_call_becomes_a_correctable_error_not_a_crash():
    call = ToolCall(id="1", name="run_shell", arguments={}, raw_arguments="{broken")
    result = core._execute_call(call)
    assert result.startswith("error: invalid arguments")
    assert "run_shell" in result
    assert "{broken" in result


def test_that_error_is_classified_as_a_usage_error_so_it_is_learned():
    """The wording must match the markers, or the mistake recurs forever."""
    call = ToolCall(id="1", name="run_shell", arguments={}, raw_arguments="{broken")
    assert core._is_usage_error(core._execute_call(call))


def test_a_well_formed_call_still_executes():
    call = ToolCall(id="1", name="run_shell", arguments={"command": "echo alive"})
    assert core._execute_call(call).strip() == "alive"


def test_the_run_survives_a_malformed_call_and_can_continue(monkeypatch):
    """End to end: the turn that would previously have killed the task now
    feeds the error back and lets the model recover."""
    seen = []

    class Provider:
        model = "fake"

        def complete(self, messages, tools=None, system=None):
            seen.append(messages)
            if len(seen) == 1:
                return Response(content="", model="fake", raw={}, tool_calls=[
                    ToolCall(id="1", name="run_shell", arguments={},
                             raw_arguments='{"command": "echo hi"}{"oops": 1}')
                ])
            return Response(content="recovered", model="fake", tool_calls=[], raw={})

    monkeypatch.setattr(core, "load_provider", lambda: Provider())
    monkeypatch.setattr(core, "log_exchange", lambda **k: None)
    monkeypatch.setattr(core.retrieval, "relevant_memories", lambda *a, **k: "")
    monkeypatch.setattr(core.history, "recent_turns", lambda *a, **k: [])

    answer = core.run("go")
    assert answer == "recovered"
    # the model was shown the error rather than the task dying
    tool_messages = [m for m in seen[-1] if isinstance(m, Message) and m.role == "tool"]
    assert tool_messages and "invalid arguments" in tool_messages[-1].content
