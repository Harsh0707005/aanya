"""Finished-task results were spoken aloud in full.

Reported three times. A hard character trim was tried and removed (it cut
mid-thought), then prompt guidance in voice_addendum.md — which holds for
ordinary replies but not for a code task, whose result ends with a real
deliverable: commit hash, migration name, file paths, an env var to set and
numbered deploy steps. manager.format_announcement spoke task.result verbatim,
so all of that was read out.

Fixed by summarising the SPOKEN/on-screen copy only. The terminal banner and
the stored result keep the full text.
"""

import orchestrator.tasks.summarize as summarize
from orchestrator.manager import format_announcement
from orchestrator.tasks.registry import Task, TaskStatus


# The real result from the reported session, trimmed to its shape.
_LONG_RESULT = """Done — it's built, committed and pushed to `main` (`d351a21`), and the working
tree is clean. Here's the short version:

**What went in:** a webhook receiver at `app/api/webhooks/nimbuspost`, plus a
mapping/verify module in `lib/shipping/nimbuspostWebhook.ts` and an audit table
(`NimbusPostWebhookEvent`) with its migration. It verifies the HMAC signature,
finds the order by AWB, only moves status forward, and reuses your existing
WhatsApp + email functions.

**Status mapping:** `shipped`, `in transit`, `out for delivery` → **SHIPPED**;
`delivered` → **DELIVERED**.

**Callback URL to register:** `https://veloxa.com/api/webhooks/nimbuspost`.

**To go live, you need to:**
1. Deploy main — the migration `add_nimbuspost_webhook_events` will run.
2. Set **`NIMBUSPOST_WEBHOOK_SECRET`** in the server `.env`.
3. In the NimbusPost dashboard, add a webhook with that URL."""

_SPOKEN = (
    "It's done and pushed. Shipping updates will now come through automatically, "
    "so orders move to shipped and delivered on their own. You'll need to add the "
    "webhook secret and register the URL in their dashboard first — want me to walk "
    "you through it?"
)


def _task(result):
    t = Task(id="t1", title="Add NimbusPost webhook auto status-updates", request="r")
    t.status = TaskStatus.DONE
    t.result = result
    return t


class _FakeProvider:
    def __init__(self, reply=_SPOKEN):
        self.reply = reply
        self.system = None
        self.calls = 0

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        self.system = system

        class _R:
            content = self.reply
            model = "fake"
            tool_calls = []

        return _R()


def _fake(monkeypatch, reply=_SPOKEN):
    p = _FakeProvider(reply)
    monkeypatch.setattr("orchestrator.config.load_provider", lambda: p)
    return p


# ------------------------------------------------------------- the summariser

def test_a_long_result_is_summarised_for_speech(monkeypatch):
    _fake(monkeypatch)
    spoken = summarize.for_speech(_LONG_RESULT)
    assert spoken == _SPOKEN
    assert len(spoken) < len(_LONG_RESULT) / 3


def test_the_prompt_rules_out_what_a_person_would_never_say(monkeypatch):
    p = _fake(monkeypatch)
    summarize.for_speech(_LONG_RESULT)
    prompt = p.system.lower()
    for banned in ("commit hash", "file paths", "line numbers", "urls",
                   "environment-variable", "numbered setup"):
        assert banned in prompt, f"{banned!r} not ruled out"


def test_a_short_result_is_left_alone_and_costs_nothing(monkeypatch):
    """No provider call at all — most task results are already fine."""
    p = _fake(monkeypatch)
    short = "Done — 3 unread emails from Raj."
    assert summarize.for_speech(short) == short
    assert p.calls == 0


def test_a_summariser_failure_never_loses_the_result(monkeypatch):
    def _boom():
        raise RuntimeError("provider down")

    monkeypatch.setattr("orchestrator.config.load_provider", _boom)
    assert summarize.for_speech(_LONG_RESULT) == _LONG_RESULT


def test_an_empty_or_longer_summary_is_rejected(monkeypatch):
    """A summariser that returns nothing, or something longer, has not done its
    job — speaking the original is the safer failure."""
    _fake(monkeypatch, reply="")
    assert summarize.for_speech(_LONG_RESULT) == _LONG_RESULT
    _fake(monkeypatch, reply=_LONG_RESULT + " and more")
    assert summarize.for_speech(_LONG_RESULT) == _LONG_RESULT


# ------------------------------------------------------------- the wiring

def test_voice_announcements_speak_the_summary(monkeypatch):
    _fake(monkeypatch)
    msg = format_announcement("done", _task(_LONG_RESULT), voice=True)
    assert _SPOKEN in msg
    for never_spoken in ("d351a21", "nimbuspostWebhook.ts", "NIMBUSPOST_WEBHOOK_SECRET",
                         "https://veloxa.com"):
        assert never_spoken not in msg, f"{never_spoken!r} was going to be read aloud"


def test_the_full_result_is_kept_everywhere_it_is_read(monkeypatch):
    """Text mode prints it, and the terminal banner shows it — summarising is
    for the ear only, so no detail is actually lost."""
    p = _fake(monkeypatch)
    task = _task(_LONG_RESULT)
    msg = format_announcement("done", task, voice=False)
    assert _LONG_RESULT in msg
    assert p.calls == 0, "text mode must not pay for a summariser call"
    assert task.result == _LONG_RESULT, "the stored result must be untouched"


def test_the_announcer_guard_does_not_pay_for_a_summary(monkeypatch):
    """loop.py calls format_announcement once just to ask 'is this worth
    announcing'. That call must stay free."""
    import inspect

    from orchestrator.voice import loop

    src = inspect.getsource(loop._enqueue_announcement)
    # Comments legitimately mention voice=True to explain its absence.
    code = "\n".join(
        line for line in src.splitlines() if not line.strip().startswith("#")
    )
    assert "format_announcement(kind, task, detail)" in code
    assert "voice=True" not in code
