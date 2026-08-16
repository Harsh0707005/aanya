"""Tests for _tool_call_wire / _to_openai_messages (orchestrator.providers.
openai_provider) — the shared message-building logic used by the OpenAI,
DeepSeek, and Gemini adapters (all three speak the OpenAI wire format).

Real incident this covers: Gemini attaches an opaque `extra_content.google.
thought_signature` to a tool call when the model used internal reasoning to
choose it, and REJECTS the next request with a 400 if that signature isn't
echoed back exactly when replaying the assistant's own prior tool-call
message. The fix (`ToolCall.raw`, base.py) is provider-agnostic — verified
here at the shared-logic level, not just against Gemini specifically.
"""

import json

from orchestrator.providers.base import Message, ToolCall
from orchestrator.providers.openai_provider import _to_openai_messages, _tool_call_wire


def test_tool_call_wire_prefers_raw_when_present_and_shaped_correctly():
    raw = {
        "id": "call_1", "type": "function",
        "function": {"name": "read_file", "arguments": '{"path": "/tmp/x"}'},
        "extra_content": {"google": {"thought_signature": "opaque-blob"}},
    }
    tc = ToolCall(id="call_1", name="read_file", arguments={"path": "/tmp/x"}, raw=raw)
    assert _tool_call_wire(tc) is raw
    assert _tool_call_wire(tc)["extra_content"]["google"]["thought_signature"] == "opaque-blob"


def test_tool_call_wire_falls_back_when_raw_is_none():
    """The common/default case (Claude-originated calls, or any adapter that
    never sets .raw) — must reconstruct the minimal shape, unchanged from
    before this feature existed."""
    tc = ToolCall(id="call_2", name="read_file", arguments={"path": "/tmp/y"}, raw=None)
    wire = _tool_call_wire(tc)
    assert wire == {
        "id": "call_2", "type": "function",
        "function": {"name": "read_file", "arguments": json.dumps({"path": "/tmp/y"})},
    }


def test_tool_call_wire_falls_back_when_raw_is_not_openai_shaped():
    """Defensive: if .raw is set but doesn't look like an OpenAI tool-call
    dict (no "function" key), don't trust it blindly — reconstruct instead."""
    tc = ToolCall(id="call_3", name="read_file", arguments={"path": "/z"}, raw={"unexpected": "shape"})
    wire = _tool_call_wire(tc)
    assert wire["function"]["name"] == "read_file"
    assert "unexpected" not in wire


def test_to_openai_messages_roundtrips_raw_tool_call_dict_in_assistant_message():
    msg = Message(
        role="assistant",
        content="",
        tool_calls=[
            ToolCall(
                id="call_1", name="get_weather", arguments={"city": "Paris"},
                raw={
                    "id": "call_1", "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'},
                    "extra_content": {"google": {"thought_signature": "sig-abc"}},
                },
            )
        ],
    )
    out = _to_openai_messages([msg])
    assert len(out) == 1
    wire_call = out[0]["tool_calls"][0]
    assert wire_call["extra_content"]["google"]["thought_signature"] == "sig-abc"


def test_to_openai_messages_still_works_for_tool_calls_without_raw():
    """Regression guard: the common path (no raw, e.g. OpenAI/DeepSeek today,
    or any Claude-originated call in a mixed-provider conversation) must
    produce exactly the same shape as before this feature existed."""
    msg = Message(
        role="assistant", content=None,
        tool_calls=[ToolCall(id="call_9", name="run_shell", arguments={"command": "ls"})],
    )
    out = _to_openai_messages([msg])
    assert out == [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_9", "type": "function",
                    "function": {"name": "run_shell", "arguments": json.dumps({"command": "ls"})},
                }
            ],
        }
    ]
