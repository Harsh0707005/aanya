"""Tests for the learning layer: redaction, volatility filtering, tool-usage
lessons, and parameterized procedure mining.

These are the parts that decide what aanya writes into long-term memory, so the
coverage is deliberately weighted toward what must NOT be learned — a stale or
leaked fact is far more damaging than a missing one.
"""

from orchestrator import core
from orchestrator.memory import consolidate
from orchestrator.memory.redact import looks_volatile, redact


# ---------------- redaction ----------------

def test_redacts_labelled_secrets():
    assert "sk-abcdef123456" not in redact("api_key=sk-abcdef123456")
    assert "hunter2" not in redact("password: hunter2")
    assert "AANYA_API_TOKEN" in redact("AANYA_API_TOKEN=fakeGkuqHOOrRdEw7mJ315BCOr2eDvlTBTkl5ppPKdz")
    assert "fakeGkuqHOOrRdEw7mJ315BCOr2eDvlTBTkl5ppPKdz" not in redact(
        "AANYA_API_TOKEN=fakeGkuqHOOrRdEw7mJ315BCOr2eDvlTBTkl5ppPKdz"
    )


def test_redacts_bearer_and_aws_keys():
    assert "eyJhbGciOiJIUzI1NiJ9" not in redact("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9")
    assert "AKIAIOSFODNN7EXAMPLE" not in redact("cred=AKIAIOSFODNN7EXAMPLE")


def test_redacts_presigned_url_signature():
    url = "https://s3.amazonaws.com/x.env?X-Amz-Signature=48b9e90e3724938aeb80214a9fdff6f904b10ed1"
    out = redact(url)
    assert "48b9e90e3724938aeb80214a9fdff6f904b10ed1" not in out
    assert "X-Amz-Signature=" in out  # shape preserved, value gone


def test_redacts_ssh_key_material():
    assert "AAAAC3NzaC1lZDI1NTE5AAAAIBK8MTI8VaSqDZj0Zbb" not in redact(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBK8MTI8VaSqDZj0Zbb user@host"
    )


def test_redaction_leaves_ordinary_text_alone():
    """Over-redaction would gut the very data the extractor learns from."""
    text = "action=generic_call, service=ssm, operation=SendCommand, region=ap-south-1"
    assert redact(text) == text
    assert redact("the app lives at /opt/aanya and runs on port 8080") == (
        "the app lives at /opt/aanya and runs on port 8080"
    )


def test_redact_handles_empty():
    assert redact(None) == "" and redact("") == ""


# ---------------- volatility (what must never be learned) ----------------

def test_live_values_are_flagged_volatile():
    for text in [
        "The Aanya API token is y16t3reQAnMRgPQ",
        "The server's Elastic IP is 203.0.113.12",
        "The aanya service is currently running",
        "The instance is currently stopped",
        "CommandId 2e837172-731b-45d5-abd2 was used",
        "There are 3 unread emails right now",
    ]:
        assert looks_volatile(text), f"should be volatile: {text}"


def test_durable_knowledge_is_not_flagged():
    """Procedures and stable identities must survive the filter, or the whole
    learning system stores nothing."""
    for text in [
        "To run a shell command on an EC2 instance, call SendCommand then poll "
        "ListCommandInvocations for the result.",
        "The aanya app is deployed at /opt/aanya on the server.",
        "The systemd unit for the app is named aanya.",
        "aws_integration exposes a generic_call action for arbitrary AWS APIs.",
    ]:
        assert not looks_volatile(text), f"should be durable: {text}"


# ---------------- tool-usage lessons ----------------

def test_usage_errors_are_distinguished_from_service_errors():
    """Only malformed-call errors are durable; transient failures must not be
    learned or they'd outlive the outage as false lessons."""
    assert core._is_usage_error(
        "error: invalid arguments for 'aws_integration' — unknown parameter(s): command"
    )
    assert core._is_usage_error("error: unknown tool 'render'")
    # transient / service-level — must NOT become a lesson
    assert not core._is_usage_error("error: rate limit exceeded, try again later")
    assert not core._is_usage_error("error: command timed out after 60s")
    assert not core._is_usage_error("error: board not found: veloxy")
    assert not core._is_usage_error("ok, done")


def test_lesson_recorded_only_on_failure_then_success(monkeypatch):
    recorded = []
    import orchestrator.memory.store as store

    monkeypatch.setattr(store, "record_lesson", lambda t, l: recorded.append((t, l)))

    attempts: dict = {}
    # The exact shape seen in real use: a usage error, then the call that worked.
    core._note_attempt(
        attempts, "aws_integration", {"action": "ssm_session_command", "command": "uname -a"},
        "error", "error: invalid arguments — unknown parameter(s): command",
    )
    core._note_attempt(
        attempts, "aws_integration",
        {"action": "generic_call", "service": "ssm", "operation": "SendCommand"},
        "ok", "CommandId abc",
    )
    core._flush_lessons(attempts)

    assert len(recorded) == 1
    tool, lesson = recorded[0]
    assert tool == "aws_integration"
    assert "command" in lesson and "SendCommand" in lesson


def test_no_lesson_without_a_working_alternative(monkeypatch):
    """A failure alone teaches nothing actionable — don't record half a lesson."""
    recorded = []
    import orchestrator.memory.store as store

    monkeypatch.setattr(store, "record_lesson", lambda t, l: recorded.append((t, l)))
    attempts: dict = {}
    core._note_attempt(attempts, "some_tool", {"a": 1}, "error", "error: unknown parameter(s): a")
    core._flush_lessons(attempts)
    assert recorded == []


def test_no_lesson_when_everything_worked(monkeypatch):
    recorded = []
    import orchestrator.memory.store as store

    monkeypatch.setattr(store, "record_lesson", lambda t, l: recorded.append((t, l)))
    attempts: dict = {}
    core._note_attempt(attempts, "run_shell", {"command": "ls"}, "ok", "file.txt")
    core._flush_lessons(attempts)
    assert recorded == []


def test_two_distinct_mistakes_on_the_same_tool_both_become_lessons(monkeypatch):
    """Real bug: only failures[0] was ever recorded, so a run that hit a SECOND,
    different usage mistake on the same tool after already self-correcting the
    first one silently lost it. Reproduces the exact real case: update_memory's
    `memory_id` param wrong, self-corrected, then `new_content` ALSO wrong
    (mixed up with sibling tool `remember`'s `content` param) later in the same
    run — both must survive to become separate lessons."""
    recorded = []
    import orchestrator.memory.store as store

    monkeypatch.setattr(store, "record_lesson", lambda t, l: recorded.append((t, l)))

    attempts: dict = {}
    core._note_attempt(
        attempts, "update_memory", {"id": 658, "new_content": "..."},
        "error", "error: invalid arguments — unknown parameter(s): id; missing required parameter(s): memory_id",
    )
    core._note_attempt(
        attempts, "update_memory", {"memory_id": 658, "new_content": "..."},
        "ok", "Updated memory #658.",
    )
    core._note_attempt(
        attempts, "update_memory", {"memory_id": 665, "content": "..."},
        "error", "error: invalid arguments — unknown parameter(s): content; missing required parameter(s): new_content",
    )
    core._note_attempt(
        attempts, "update_memory", {"memory_id": 665, "new_content": "..."},
        "ok", "Updated memory #665.",
    )
    core._flush_lessons(attempts)

    assert len(recorded) == 2, f"expected both distinct mistakes recorded, got {recorded}"
    lessons_text = " | ".join(l for _t, l in recorded)
    assert "memory_id" in lessons_text
    assert "new_content" in lessons_text


def test_the_same_mistake_repeated_several_times_writes_one_lesson_not_several(monkeypatch):
    """Real case: the identical wrong call was retried 4 times in a row before
    self-correcting. Must not write 4 near-duplicate lesson rows for one
    underlying mistake — dedup by the error text, not by call count."""
    recorded = []
    import orchestrator.memory.store as store

    monkeypatch.setattr(store, "record_lesson", lambda t, l: recorded.append((t, l)))

    attempts: dict = {}
    same_error = "error: invalid arguments — unknown parameter(s): id; missing required parameter(s): memory_id"
    for _ in range(4):
        core._note_attempt(
            attempts, "update_memory", {"id": 1, "new_content": "x"}, "error", same_error,
        )
    core._note_attempt(
        attempts, "update_memory", {"memory_id": 1, "new_content": "x"}, "ok", "Updated memory #1.",
    )
    core._flush_lessons(attempts)

    assert len(recorded) == 1, f"expected one deduped lesson, got {len(recorded)}: {recorded}"


def test_flush_lessons_never_raises(monkeypatch):
    """Learning is best-effort and must never break an answer already produced."""
    import orchestrator.memory.store as store

    def boom(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "record_lesson", boom)
    attempts: dict = {}
    core._note_attempt(attempts, "t", {"a": 1}, "error", "error: unknown parameter(s): a")
    core._note_attempt(attempts, "t", {"b": 2}, "ok", "fine")
    core._flush_lessons(attempts)  # must not raise


# ---------------- parameterized procedure steps ----------------

def test_step_label_includes_the_operation():
    """Bare tool names made every single-tool pathway collapse into one step,
    which is why earlier mining learned nothing useful."""
    send = consolidate._step_label({
        "tool_name": "aws_integration",
        "args_preview": "action=generic_call, service=ssm, operation=SendCommand",
    })
    poll = consolidate._step_label({
        "tool_name": "aws_integration",
        "args_preview": "action=generic_call, service=ssm, operation=ListCommandInvocations",
    })
    assert send != poll  # the pathway survives instead of collapsing
    assert "SendCommand" in send and "ListCommandInvocations" in poll


def test_step_label_falls_back_to_tool_name():
    assert consolidate._step_label({"tool_name": "run_shell", "args_preview": "command=ls"}) == "run_shell"
    assert consolidate._step_label({"tool_name": "read_file"}) == "read_file"


# ---------------- lesson signatures (2026-08-29 incident) ----------------

_WAIT_FOR_ERR = (
    "error: invalid arguments for 'browser_wait_for' — unknown parameter(s): seconds. "
    "Do NOT guess parameter names. This tool's exact parameters are: time, text, textGone. "
    "If unsure, call get_tool_schema(['browser_wait_for']) to see the full schema, then call it correctly."
)
_SELECT_ERR = (
    "error: invalid arguments for 'browser_select_option' — unknown parameter(s): value; "
    "missing required parameter(s): values. Do NOT guess parameter names. This tool's exact "
    "parameters are: element, target (required), values (required). If unsure, call "
    "get_tool_schema(['browser_select_option']) to see the full schema, then call it correctly."
)


def test_lesson_is_keyed_on_the_mistake_not_the_argument_values(monkeypatch):
    """Real incident: browser_wait_for was called wrongly with seconds=6,
    timeout=12000 and timeout_seconds=4 across runs, and the store ended up
    with three rows at support 1, none of them naming the right parameter.
    The same wrong parameter with different VALUES must be ONE lesson, and
    that lesson must say what the right parameters are."""
    recorded = []
    import orchestrator.memory.store as store

    monkeypatch.setattr(store, "record_lesson", lambda t, l: recorded.append((t, l)))
    attempts: dict = {}
    core._note_attempt(attempts, "browser_wait_for", {"seconds": 6}, "error", _WAIT_FOR_ERR)
    core._note_attempt(attempts, "browser_wait_for", {"seconds": 12}, "error", _WAIT_FOR_ERR)
    core._note_attempt(attempts, "browser_wait_for", {"time": 3}, "ok", "waited")
    core._flush_lessons(attempts)

    assert len(recorded) == 1, recorded
    lesson = recorded[0][1]
    assert "seconds" in lesson and "time" in lesson and "textGone" in lesson
    assert "12" not in lesson and "=6" not in lesson  # no values baked in
    assert not lesson.startswith("Calling ")  # corrective form, not a raw dump


def test_lesson_text_is_identical_across_runs_with_different_values():
    a = core._lesson_text("browser_select_option", _SELECT_ERR,
                          core._signature_preview({"target": "f1e22", "values": ["PhD"]}))
    b = core._lesson_text("browser_select_option", _SELECT_ERR,
                          core._signature_preview({"target": "e9", "values": ["Ohio"]}))
    # Different refs and values, identical lesson → the store's upsert on
    # (tool_name, lesson) reinforces ONE row instead of adding another.
    assert a == b
    assert "has no parameter(s) value" in a and "requires values" in a
    assert "target (required), values (required)" in a
    for leaked in ("f1e22", "PhD", "e9", "Ohio"):
        assert leaked not in a


def test_signature_keeps_enum_like_values_but_elides_ids_refs_and_free_text():
    sig = core._signature_preview({
        "action": "generic_call", "operation": "SendCommand",
        "memory_id": 658, "target": "f189e224",
        "text": "PhD candidate in Clinical Chemistry", "region": "ap-south-1",
    })
    assert "action=generic_call" in sig and "operation=SendCommand" in sig
    for leaked in ("658", "f189e224", "PhD candidate", "ap-south-1"):
        assert leaked not in sig


def test_non_parameter_usage_error_still_yields_a_lesson_without_values():
    err = ("error: invalid arguments for 'run_shell' — the arguments you sent were not valid "
           "JSON, so nothing was run. You sent: {bad json. Send this call again with well-formed JSON arguments.")
    text = core._lesson_text("run_shell", err, core._signature_preview({"command": "ls -la /tmp"}))
    assert text.startswith("run_shell fails with:")
    assert "ls -la" not in text and "{bad json" not in text


import os as _os
import pytest as _pytest


@_pytest.mark.skipif(not _os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")
def test_corrective_lesson_outranks_a_newer_raw_dump_at_equal_support():
    """Legacy mechanical lessons were verbatim error dumps. At equal support the
    newest row used to win, so the model was shown the failing call and never
    the fix. The corrective form must rank first regardless of recency."""
    import psycopg
    from orchestrator.memory import store

    tool = "zz_lesson_order_probe"
    dump = ("Calling zz_lesson_order_probe with (x=1) fails: error: unknown parameter(s): x "
            "— the call that worked used (y=1).")
    fix = "zz_lesson_order_probe has no parameter(s) x; its exact parameters are: y. A call shaped (y=…) worked."
    conn = psycopg.connect(_os.environ["DATABASE_URL"])
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM lessons WHERE tool_name = %s", (tool,))
            cur.execute("INSERT INTO lessons (tool_name, lesson, last_seen_at) VALUES (%s, %s, now() - interval '1 hour')", (tool, fix))
            cur.execute("INSERT INTO lessons (tool_name, lesson, last_seen_at) VALUES (%s, %s, now())", (tool, dump))
        conn.commit()
        rows = [r["lesson"] for r in store.lessons_for_tools([tool])]
        assert rows and rows[0] == fix, rows
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM lessons WHERE tool_name = %s", (tool,))
        conn.commit()
        conn.close()
