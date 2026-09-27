"""Decision (d): "was this a real instruction?" gate — VOICE ONLY, never
text mode. Needs the PREVIOUS turn as context (short legit voice turns like
"continue"/"try again"/"check again"/"is it stuck" are indistinguishable
from junk in isolation). Must be ASYMMETRIC: reject only when confidently
junk; default to processing when unsure, since silently swallowing a real
instruction is far worse than acting on a junk one.

How voice turns are identified (investigated, not assumed): `exchanges` has
no explicit "channel" column. Voice turns are the ones with `source IS NULL`
whose `conversation_id` joins to a `conversations` row with `source='voice'`
(conversations.source is a real column: 'voice'/'pwa'/'tui'). There is also a
separate bucket of `source IS NULL AND conversation_id IS NULL` rows — on
inspection (see the report) these are clearly synthetic/test probes (marker
strings like "ISOL-POOL-WORK-...", repeated "anya, anya, anya, ..." wake-word
stress tests, a deliberately-garbled pangram), NOT real voice traffic, so
they are excluded from this measurement rather than assumed to be old voice
data.

Within the confirmed-voice set, an empirical audit of every 1-8 word
utterance (see the report for the full list) found real junk (zero
actionable content) to be RARE — in this dataset, essentially just a bare
wake word ("aanya,") and a filler ("uh"). Nearly everything else that is
short ("continue", "try again", "check again", "is it stuck", "done",
"added 400", "login done", "skip this do next", even garbled transcriptions
like "jag again"/"cehck in recent 5 days") turned out to be a genuine,
actionable instruction, several of which the real system correctly acted on
(recorded tool calls exist for most of them). This is itself a finding,
reported honestly: the risk profile here is dominated by FALSE REJECTION,
not by an abundance of real junk to catch.

Because DB-confirmed pure junk is so scarce (2 examples), this harness
supplements the junk set with a few REAL, already-documented Whisper
non-speech hallucination artifacts from this exact project's own history
(recorded in CLAUDE.md's "A task ran twice" / wake-word sections — e.g. a
silence sample transcribing to "you", noise transcribing to ". .") — these
never became full `exchanges` rows precisely BECAUSE `stt.py`'s
`_is_non_speech` (no_speech_prob) filter already screens most of this class
out upstream, before a Jev-style gate would ever see it. That upstream
filter is explicitly excluded from consideration here per the brief (already
solved deterministically, for free, with ~65x separation — see report).
"""

from __future__ import annotations

import asyncio
import re

from orchestrator.providers.jev import JevClient, NoulQuestion

from . import common

# Only reject when Jev is quite confident it's junk — the whole point of the
# asymmetric design. Reported at a couple of neighboring thresholds too, since
# the choice materially trades rejection-rate against false-rejection-rate.
_REJECT_THRESHOLDS = [0.10, 0.20, 0.30, 0.50]
_PRIMARY_THRESHOLD = 0.20

# Rough token cost of a full DeepSeek manager turn this gate would avoid —
# reusing THIS project's own already-measured, already-documented figure
# (CLAUDE.md, "Latency: profiling the processing window", 2026-08-07) rather
# than re-deriving a fresh estimate from scratch. Stated explicitly as an
# assumption, not re-verified here.
_ASSUMED_AVOIDED_TURN_PROMPT_TOKENS = 14000

# Pure filler/backchannel tokens, and the wake word said with nothing else —
# the ONLY pattern this harness found, on manual inspection of every
# confirmed-voice 1-8 word utterance, to be genuinely content-free.
_FILLER_TOKENS = {"uh", "um", "umm", "uhh", "hmm", "huh", "er", "erm"}
_WAKE_WORD_ALONE = {"aanya", "anya", "ana", "aanaya"}

# Real, previously-documented (in this project's own CLAUDE.md) Whisper
# non-speech hallucination outputs — NOT rows in the exchanges table (the
# no_speech_prob filter already screens these out before they'd become one).
_DOCUMENTED_HALLUCINATIONS = ["you", ". .", "Thank you for watching."]


def _strip_punct(text: str) -> str:
    return re.sub(r"[^\w\s]", "", text or "").strip().lower()


def _word_count(text: str) -> int:
    return len(text.strip().split())


def _fetch_confirmed_voice_short_utterances(conn, max_words: int = 8) -> list[dict]:
    cur = conn.cursor()
    cur.execute(
        """
        select e.id, e.query, e.conversation_id, e.created_at
        from exchanges e join conversations c on e.conversation_id = c.id::text
        where e.source is null and c.source = 'voice'
          and array_length(regexp_split_to_array(trim(e.query), '\\s+'), 1) <= %s
        order by e.created_at
        """,
        (max_words,),
    )
    return common.rows_as_dicts(cur)


def _previous_turn_context(conn, row: dict) -> str:
    cur = conn.cursor()
    cur.execute(
        """
        select response from exchanges
        where conversation_id = %s and created_at < %s
        order by created_at desc limit 1
        """,
        (row["conversation_id"], row["created_at"]),
    )
    prev = cur.fetchone()
    if not prev:
        return "(no previous turn — this is the first utterance in the session)"
    return common.clip(prev[0], 400)


def _classify_and_split(conn, rows: list[dict]) -> tuple[list[dict], list[dict]]:
    junk, legit = [], []
    for r in rows:
        stripped = _strip_punct(r["query"])
        if stripped in _FILLER_TOKENS or stripped in _WAKE_WORD_ALONE:
            r["context"] = _previous_turn_context(conn, r)
            r["source"] = "exchanges_table"
            junk.append(r)
        else:
            r["context"] = _previous_turn_context(conn, r)
            r["source"] = "exchanges_table"
            legit.append(r)
    return junk, legit


async def _ask_batch(jev: JevClient, items: list[dict]) -> tuple:
    state = (
        "You are judging, one at a time, whether short utterances heard by a personal voice "
        "assistant's microphone are genuine speech directed at the assistant (process it) or "
        "meaningless noise/filler that happened to get transcribed (ignore it). Judge each "
        "question independently using the context and utterance given inside that question."
    )
    questions = {}
    for i, item in enumerate(items):
        qid = f"u_{i}"
        questions[qid] = NoulQuestion(
            instructions={
                "previous_turn_the_assistant_said_or_none": item.get("context", "(none)"),
                "utterance_just_heard": item["query"],
                "task": (
                    "Is this a real instruction/acknowledgement the assistant should act on, or "
                    "meaningless noise (mic pickup, filler, an unintelligible fragment)? Default to "
                    "TRUE (process it) unless CONFIDENT it is noise — silently ignoring a real "
                    "instruction is far worse than processing a junk one."
                ),
            },
            criteria={"true": "genuine instruction/acknowledgement, process it", "false": "meaningless noise, ignore it"},
        )
    result = await jev.ask(state, questions, timeout_seconds=20.0)
    return result, questions


def _run_set(jev: JevClient, name: str, items: list[dict]) -> tuple[list[dict], dict]:
    if not items:
        return [], {"n": 0}
    with common.Timer() as t_jev:
        result, questions = asyncio.run(_ask_batch(jev, items))
    if not result.ok:
        print(f"  [{name}] jev batch call failed: {result.reason}")
        return [], {"n": len(items), "jev_ok": False, "jev_reason": result.reason}

    rows = []
    for i, item in enumerate(items):
        ans = result.get(f"u_{i}")
        rows.append(
            {
                "set": name,
                "exchange_id": item.get("id"),
                "utterance_source": item.get("source", "documented_non_db_hallucination_example"),
                "query": item["query"],
                "context_preview": (item.get("context") or "")[:120],
                "jev_noul": ans.noul if ans else None,
            }
        )
    common.write_csv(common.evidence_dir_for("decision_d") / f"{name}_cases.csv", rows)
    with common.JsonlWriter(common.evidence_dir_for("decision_d") / f"{name}_cases.jsonl") as writer:
        for r in rows:
            writer.write(r)

    summary = {
        "n": len(rows),
        "jev_ok": True,
        "jev_latency_s": round(t_jev.seconds, 3),
        "jev_input_tokens": result.input_tokens,
        "jev_output_tokens": result.output_tokens,
        "mean_noul": round(common.mean([r["jev_noul"] for r in rows]), 3),
    }
    for thr in _REJECT_THRESHOLDS:
        rejected = [r for r in rows if r["jev_noul"] is not None and r["jev_noul"] < thr]
        summary[f"rejection_rate_at_threshold_{thr}"] = common.pct(len(rejected), len(rows))
    return rows, summary


def run(limit: int, jev: JevClient) -> dict:
    with common.db_connection() as conn:
        confirmed_voice_rows = _fetch_confirmed_voice_short_utterances(conn, max_words=8)
        print(f"[decision_d] {len(confirmed_voice_rows)} confirmed-voice utterances of <=8 words")

        junk_from_db, legit_from_db = _classify_and_split(conn, confirmed_voice_rows)
        print(
            f"[decision_d] classifier split: {len(junk_from_db)} DB-confirmed junk, "
            f"{len(legit_from_db)} DB-confirmed legitimate short instructions"
        )

        documented_extra_junk = [
            {"id": None, "query": q, "context": "(no linked conversation — a documented historical STT hallucination artifact)"}
            for q in _DOCUMENTED_HALLUCINATIONS
        ]

        junk_set = junk_from_db + documented_extra_junk
        # `--limit` doesn't mean "sample size" here the way it does for a/b/c:
        # the whole confirmed-voice population of short utterances is small
        # enough (a few dozen to ~100) to score in ONE affordable parallel
        # Jev call, and subsampling it would just throw away real signal for
        # no reason — so this deliberately uses ALL of them, capped only at a
        # sanity ceiling far above what this dataset actually has.
        _HARD_CEILING = 300
        legit_set = legit_from_db[:_HARD_CEILING]

    print(f"[decision_d] final junk set n={len(junk_set)}, legit set n={len(legit_set)}")

    junk_rows, junk_summary = _run_set(jev, "junk", junk_set)
    legit_rows, legit_summary = _run_set(jev, "legit", legit_set)

    avoided_tokens_saved_per_rejected_turn = _ASSUMED_AVOIDED_TURN_PROMPT_TOKENS
    summary = {
        "decision": "d_voice_junk_gate",
        "n_confirmed_voice_utterances_le_8_words": len(confirmed_voice_rows),
        "n_db_confirmed_pure_junk": len(junk_from_db),
        "n_db_confirmed_legit_short_instructions": len(legit_from_db),
        "junk_set": junk_summary,
        "legit_set": legit_summary,
        "primary_threshold": _PRIMARY_THRESHOLD,
        "primary_rejection_rate_on_junk": junk_summary.get(f"rejection_rate_at_threshold_{_PRIMARY_THRESHOLD}"),
        "primary_false_rejection_rate_on_legit": legit_summary.get(f"rejection_rate_at_threshold_{_PRIMARY_THRESHOLD}"),
        "assumed_deepseek_turn_prompt_tokens_avoided_per_correct_rejection": avoided_tokens_saved_per_rejected_turn,
        "cost_assumption_source": (
            "Reuses this project's own already-measured figure from CLAUDE.md's "
            "'Latency: profiling the processing window' entry (2026-08-07): ~13,800-15,700 "
            "prompt tokens shipped per manager turn. Not re-derived here."
        ),
        "honesty_note": (
            "Real, DB-confirmed pure junk among confirmed-voice utterances is rare in this "
            "dataset (2 examples found across the whole <=8-word audit) — the junk set above "
            "is supplemented with documented-but-not-DB-backed historical hallucination "
            "artifacts to get a less trivially small sample. The dominant risk here is false "
            "rejection of real short instructions, not an abundance of junk to catch."
        ),
    }
    common.write_json(common.evidence_dir_for("decision_d") / "summary.json", summary)
    print(f"[decision_d] summary: {summary}")
    return summary
