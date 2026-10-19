"""The information-gain circuit breaker: thrashing by variation.

Catches the failure _LoopBreaker misses — calls that LOOK different (new
params/pages/ids) but produce results the agent has effectively already seen.
Scenario-agnostic: it measures result novelty, never tool content.
"""
from orchestrator.core import (
    _InfoGainTracker,
    _result_fingerprint,
    _INFO_WINDOW,
)


class _Call:
    def __init__(self, name, arguments=None):
        self.name = name
        self.arguments = arguments or {}


def test_fingerprint_collapses_ids_numbers_hashes():
    # Two "accepted" sends that differ only in the wamid/ids are NOT new info.
    a = '{"messages":[{"id":"wamid.HBgMOTE5NzE0ABC==","message_status":"accepted"}]}'
    b = '{"messages":[{"id":"wamid.HBgMZZZ99XYZ==","message_status":"accepted"}]}'
    assert _result_fingerprint("send", a) == _result_fingerprint("send", b)


def test_fingerprint_distinguishes_genuinely_different_results():
    a = _result_fingerprint("ls", "instances in ap-south-1: web, db, cache")
    b = _result_fingerprint("ls", "instances in us-east-1: mail, queue")
    assert a != b


def test_churning_triggers_nudge_then_escalate():
    t = _InfoGainTracker()
    # 15 calls that all reduce to the same fingerprint (only ids change) —
    # looks busy, learns nothing.
    for i in range(_INFO_WINDOW):
        t.update(_Call("whatsapp_send"), f'{{"id":"wamid.{i}","status":"accepted"}}')
    assert t.check(20) == "nudge"        # first churn → cheap nudge
    assert t.check(21) == "none"         # cooldown: no repeat action
    # still churning well after the cooldown → escalate to the LLM check
    for i in range(5):
        t.update(_Call("whatsapp_send"), f'{{"id":"wamid.x{i}","status":"accepted"}}')
    assert t.check(31) == "escalate"


def test_genuine_variety_is_not_churning():
    t = _InfoGainTracker()
    for i in range(_INFO_WINDOW):
        t.update(_Call("ec2_list"), f"region r{i}: distinct instance set number {i*7} named host-{chr(97+i)}")
    assert t.check(20) == "none"         # every result was new → not churning


def test_meta_tools_do_not_fill_the_window():
    t = _InfoGainTracker()
    for _ in range(_INFO_WINDOW + 5):
        t.update(_Call("task_progress"), "noted")   # bookkeeping, identical
    assert t.check(20) == "none"         # ignored entirely, window stays empty


def test_warmup_no_false_positive_before_window_fills():
    t = _InfoGainTracker()
    for i in range(_INFO_WINDOW - 1):     # one short of the window
        t.update(_Call("send"), '{"status":"accepted"}')
    assert t.check(20) == "none"
