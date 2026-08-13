"""The model narrating a tool call instead of making one.

Real incident (exchange #961): asked to investigate a codebase, aanya replied
"I'll run it in the background and report back" and appended a convincing
`[Actions I took this turn: start_task(title=..., request=...)]` line. The
actions table recorded ZERO tool calls for that turn — neighbouring turns
logged 1/17/2/6, and ten real start_task calls succeeded the same day, so
nothing was broken except that the call never happened. The task never ran,
and the fabricated record was spoken aloud and shown in the HUD.

Cause: replayed history annotated each past ASSISTANT turn with the tools it
really used, in aanya's own first-person voice. Every recent assistant turn in
context therefore ended with that block, and the model completed the pattern.
"""

from orchestrator import core
from orchestrator.memory import history
from orchestrator.providers.base import Message


# ---------------------------------------------------- the replayed annotation

def _replay(actions, response="done", source=None):
    return history._exchanges_to_messages(
        [{"query": "q", "response": response, "actions": actions, "source": source}]
    )


def test_the_record_is_not_written_in_aanyas_own_voice():
    """A first-person label is imitation bait: it reads as something aanya
    said, so the model reproduces it as prose."""
    content = _replay("start_task(title=x)")[1].content
    assert "start_task(title=x)" in content, "the record must still be there"
    assert "Actions I took" not in content
    assert "I took this turn" not in content


def test_the_record_tells_the_model_not_to_reproduce_it():
    content = _replay("run_shell(command=ls)")[1].content
    assert history.ACTION_RECORD_LABEL in content
    assert "never write this yourself" in content


def test_background_task_notes_use_the_same_label():
    """The task/schedule branch had its own wording; both are context, not
    speech, so neither may look like something aanya says."""
    content = _replay("run_shell(command=ls)", source="task:t1:Some task")[0].content
    assert history.ACTION_RECORD_LABEL in content
    assert "Actions it took" not in content


# ------------------------------------------------------------ the safety net

def test_a_fabricated_record_is_stripped_from_the_answer():
    """The exact shape from the real incident."""
    answer = (
        "Good question — let me have an agent dig through the codebase.\n\n"
        "[Actions I took this turn: start_task(title=Map order lifecycle "
        "notifications, request=Investigate the codebase ...)]"
    )
    cleaned = core._strip_action_record(answer)
    assert cleaned == "Good question — let me have an agent dig through the codebase."
    assert "start_task" not in cleaned


def test_the_new_label_is_stripped_too():
    answer = f"Sure.\n\n[{history.ACTION_RECORD_LABEL}: run_shell(command=ls)]"
    assert core._strip_action_record(answer) == "Sure."


def test_stripping_warns_because_the_promised_work_never_happened(capsys):
    """Silently deleting the text would hide a fabricated tool call — the
    reply would read as a normal promise while nothing was ever dispatched."""
    core._strip_action_record("ok\n\n[Actions I took this turn: start_task(x)]")
    assert "may have DESCRIBED a tool call" in capsys.readouterr().err


def test_ordinary_answers_are_untouched():
    for answer in [
        "The order is confirmed, packed, then shipped.",
        "I used start_task to run that in the background.",  # talking about it is fine
        "See [1] and [2] for details.",
        "",
    ]:
        assert core._strip_action_record(answer) == answer


def test_stripping_is_quiet_when_there_is_nothing_to_strip(capsys):
    core._strip_action_record("a perfectly normal answer")
    assert capsys.readouterr().err == ""


# ------------------------------------------------------- end-to-end wiring
# The provider is faked and returns NO tool calls, so this can only ever
# exercise the answer path — it cannot reach a real tool. (A previous
# verification in this project patched `config.load_provider` while `core`
# imports the name directly, so the patch did nothing and the REAL provider
# ran, dispatching live work. Patch what the module actually resolves.)

class _FakeResponse:
    def __init__(self, content):
        self.content = content
        self.tool_calls = []
        self.model = "fake-model"


class _FakeProvider:
    """Returns a contaminated answer and never requests a tool."""

    def __init__(self, content):
        self._content = content

    def complete(self, messages, tools=None, system=None):
        return _FakeResponse(self._content)


def test_run_strips_the_record_before_returning_and_before_logging(monkeypatch):
    contaminated = (
        "I'll run that in the background and report back.\n\n"
        "[Actions I took this turn: start_task(title=Investigate, request=...)]"
    )
    logged = {}

    monkeypatch.setattr(core, "load_provider", lambda: _FakeProvider(contaminated))
    monkeypatch.setattr(core.history, "recent_turns", lambda: [])
    monkeypatch.setattr(core.history, "recent_work", lambda: "")
    monkeypatch.setattr(core.retrieval, "relevant_memories", lambda q: "")
    monkeypatch.setattr(core.retrieval, "learned_workflows", lambda: "")
    monkeypatch.setattr(core.retrieval, "tool_lessons", lambda names: "")
    monkeypatch.setattr(core.saved_workflows, "relevant_workflows", lambda q: "")

    def _capture(**kwargs):
        logged.update(kwargs)
        return None  # no exchange id -> no downstream bookkeeping

    monkeypatch.setattr(core, "log_exchange", _capture)

    answer = core.run("does cadsync notify on shipping?")

    assert answer == "I'll run that in the background and report back."
    assert "start_task" not in answer
    # Logging the contaminated text would replay it as history next turn and
    # teach the very pattern that produced it.
    assert "start_task" not in logged["response"]
