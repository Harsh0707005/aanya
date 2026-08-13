"""The review loop was undoing voice-mode conciseness.

Real incident: a background task in voice mode produced the correct 626-char
spoken answer — bulleted gist, ending "Want the full file-level breakdown?" —
exactly what voice_addendum.md prescribes. The reviewer, which had no idea the
result would be spoken, called that a `major` concern for "omitting the
required per-event template names, file/function references", which is severe,
so adjudication replaced it with a 2278-char file-referenced report. That
report is what got read aloud.

So the conciseness work was never broken; the reviewer was grading a spoken
answer as if it were a written document.
"""

import orchestrator.tasks.review as review_mod


# The genuine worker answer from the incident, verbatim.
_SPOKEN_ANSWER = """Mapped it. Here's the bottom line:

- **Confirmed** — yes, both: WhatsApp (`user_order_payment_confirmed`) and email.
- **Packed** — email only, **no WhatsApp**. Same for the "in processing" stage.
- **Shipped** — both: WhatsApp (`user_order_shipped`) + email.
- **Delivered** — both: WhatsApp (`user_order_delivered`) + email.

The gap is "packed" — email goes out but the user never gets a WhatsApp update
for it. Want the full file-level breakdown?"""


class _CapturingProvider:
    """Records the system prompt the reviewer was given."""

    def __init__(self, reply="OK"):
        self.reply = reply
        self.system = None

    def complete(self, messages, tools=None, system=None):
        self.system = system

        class _R:
            content = self.reply
            model = "fake"
            tool_calls = []

        return _R()


def _run_review(monkeypatch, voice, reply="OK"):
    provider = _CapturingProvider(reply)
    monkeypatch.setattr("orchestrator.config.load_provider", lambda: provider)
    verdict = review_mod.review("Map order lifecycle notifications.", _SPOKEN_ANSWER, voice=voice)
    return provider, verdict


def test_the_reviewer_is_told_the_result_will_be_spoken(monkeypatch):
    provider, _ = _run_review(monkeypatch, voice=True)
    assert "SPOKEN ALOUD" in provider.system
    assert "not incompleteness" in provider.system


def test_brevity_is_named_as_correct_not_as_a_concern(monkeypatch):
    """The specific things the reviewer wrongly demanded must be listed as
    things it may never flag."""
    provider, _ = _run_review(monkeypatch, voice=True)
    addendum = provider.system.lower()
    for forbidden in ("line numbers", "file paths", "short", "offering the full breakdown"):
        assert forbidden in addendum, f"{forbidden!r} not ruled out"


def test_text_mode_review_is_unchanged(monkeypatch):
    """Text mode legitimately wants detail — the addendum must not leak there."""
    provider, _ = _run_review(monkeypatch, voice=False)
    assert "SPOKEN ALOUD" not in provider.system
    assert provider.system == review_mod._REVIEWER_PROMPT_PATH.read_text().strip()


def test_review_still_reports_a_real_concern_in_voice_mode(monkeypatch):
    """Calibrating away brevity must not blind the reviewer to fabrication."""
    _, (verdict, severity, note) = _run_review(
        monkeypatch, voice=True,
        reply="CONCERNS [critical]: States a precise template ID with no evidence of a lookup.",
    )
    assert (verdict, severity) == ("concerns", "critical")
    assert "template ID" in note


# ------------------------------------------------------- adjudication length

def test_adjudication_in_voice_mode_must_not_produce_a_report(monkeypatch):
    """Even a VALID concern must not convert a spoken reply into a document —
    the adjudicated result replaces the original and is read aloud."""
    seen = {}

    def _fake_run(prompt, **kwargs):
        seen["prompt"] = prompt
        seen["kwargs"] = kwargs
        return "fixed"

    monkeypatch.setattr("orchestrator.core.run", _fake_run)
    review_mod.adjudicate("req", _SPOKEN_ANSWER, "missing evidence", voice=True)
    assert seen["kwargs"]["voice"] is True
    assert "SPOKEN ALOUD" in seen["prompt"]
    assert "do NOT" in seen["prompt"] and "written report" in seen["prompt"]


def test_adjudication_in_text_mode_keeps_full_detail(monkeypatch):
    seen = {}

    def _fake_run(prompt, **kwargs):
        seen["prompt"] = prompt
        seen["kwargs"] = kwargs
        return "fixed"

    monkeypatch.setattr("orchestrator.core.run", _fake_run)
    review_mod.adjudicate("req", "some result", "missing evidence", voice=False)
    assert seen["kwargs"]["voice"] is False
    assert "SPOKEN ALOUD" not in seen["prompt"]


def test_runner_passes_voice_through_to_both(monkeypatch):
    """The wiring is the whole fix — review() knowing about voice is useless if
    the runner never tells it."""
    import inspect

    from orchestrator.tasks import runner

    src = inspect.getsource(runner._run_task)
    assert "review(task.request, result, voice=voice)" in src
    assert "voice=voice" in src.split("adjudicate(")[1].split(")")[0]
