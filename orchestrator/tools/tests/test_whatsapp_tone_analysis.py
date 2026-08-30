"""Hermetic tests for whatsapp_tone_analysis — no live agent/LLM/network."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestrator.tools import whatsapp_tone_analysis as wta
from orchestrator.tools.whatsapp_tone_analysis import (
    _VALID_ACTIONS,
    _VALID_SOURCES,
    _compute_stats,
    _format_stats_table,
    _identify_senders,
    _local_messages_to_chat,
    _match_local_chat,
    _parse_chat,
    _resolve_source,
    _whatsapp_tone_analysis,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _ios_line(dt: datetime, sender: str, text: str) -> str:
    # WhatsApp iOS export style (zero-padded — portable across platforms)
    return (
        f"[{dt.strftime('%d/%m/%Y')}, {dt.strftime('%I:%M:%S %p')}] "
        f"{sender}: {text}"
    )


def _build_chat(
    user: str = "Harsh",
    contact: str = "Franz",
    n_days: int = 5,
    msgs_per_day: int = 4,
) -> str:
    """Build a small but realistic iOS-format chat with system + media lines."""
    start = datetime(2024, 1, 15, 9, 0, 0)
    lines = [
        f"[{start.strftime('%d/%m/%Y')}, 09:00:00 AM] {contact}: "
        "Messages and calls are end-to-end encrypted. No one outside of this "
        "chat, not even WhatsApp, can read or listen to them.",
    ]
    t = start
    samples_user = [
        "hey",
        "on it",
        "yeah that works",
        "can you send the invoice?",
        "thanks!",
        "ok",
        "bro the payment is still pending",
        "sounds good",
        "Haha fair",
        "lets sync tomorrow",
    ]
    samples_contact = [
        "Hi Harsh, hope you're well.",
        "I'll check and get back to you.",
        "Invoice attached.",
        "When can we expect payment?",
        "Perfect, thank you.",
        "Could you review the deck?",
        "Following up on this.",
        "Great working with you.",
    ]
    ui = ci = 0
    for d in range(n_days):
        for i in range(msgs_per_day):
            t = start + timedelta(days=d, hours=i * 2, minutes=i * 3)
            if i % 2 == 0:
                text = samples_contact[ci % len(samples_contact)]
                ci += 1
                lines.append(_ios_line(t, contact, text))
            else:
                text = samples_user[ui % len(samples_user)]
                ui += 1
                lines.append(_ios_line(t, user, text))
        # one media + one multiline
        t_m = start + timedelta(days=d, hours=20)
        lines.append(_ios_line(t_m, contact, "<Media omitted>"))
        t_ml = start + timedelta(days=d, hours=21)
        lines.append(_ios_line(t_ml, user, "quick note:"))
        lines.append("this is a continuation of my previous message")
    # Simulate a long contact-only streak (misattribution heuristic)
    for j in range(10):
        t = start + timedelta(days=n_days, hours=j)
        lines.append(_ios_line(t, contact, "ok" if j % 2 == 0 else "yeah"))
    return "\n".join(lines)


@pytest.fixture
def fake_passes(monkeypatch):
    """Stub both analysis passes + memory save; keep parse/stats real."""

    def fake_agent(prompt, chat_excerpt, work_dir, cancel_event=None):
        out = work_dir / "pass_a_analysis.md"
        text = (
            "## 1. Relationship arc\n"
            "Early phase (2024-01): polite onboarding. Quote: "
            "[2024-01-15 09:00] Franz: Hi Harsh, hope you're well.\n\n"
            "## 2. How the two sides communicate and interplay\n"
            "User is shorter and more casual than the contact.\n\n"
            "## 3. Forensic profile of the USER's messaging\n"
            "- Often no terminal punctuation on short replies "
            "([2024-01-15 11:00] Harsh: hey).\n"
            "- Uses fillers like 'ok', 'on it', 'yeah'.\n"
            "- Occasional '!' for thanks ([2024-01-16 13:00] Harsh: thanks!).\n\n"
            "## STYLE GUIDE\n"
            "- Tone: casual, brief, direct with this contact\n"
            "- Vocabulary: hey, on it, yeah, bro, thanks\n"
            "- Punctuation: often no period on short replies; rare '!'\n"
            "- Message length: typically under 10 words\n"
            "- Opening: 'hey'\n"
            "- Closing: 'thanks!' or 'sounds good'\n"
            "- Example: hey — on it\n"
        )
        out.write_text(text, encoding="utf-8")
        return text, None

    def fake_llm(prompt, chat_excerpt):
        text = (
            "## Relationship arc\n"
            "Phases: intro → project work → payment follow-ups.\n\n"
            "## Interplay\n"
            "Contact writes fuller sentences; user replies in fragments.\n\n"
            "## Forensic profile of the USER's messaging\n"
            "- Short messages, light emoji, filler 'ok'/'yeah'.\n"
            "- Money talk gets slightly more direct "
            "('bro the payment is still pending').\n\n"
            "## STYLE GUIDE\n"
            "- Tone: informal collaborator\n"
            "- Punctuation: sparse periods; uses '?' for asks\n"
            "- Length: 1–12 words typical\n"
            "- Do: 'hey', 'on it', 'sounds good'\n"
            "- Don't: long formal paragraphs\n\n"
            "## Pass disagreements & gaps resolved\n"
            "Agree on short user style; resolved length claim via stats.\n"
        )
        return text, None

    mem_calls: list[dict] = []

    def fake_save(person_name, style_guide):
        mem_calls.append({"person": person_name, "guide": style_guide})
        return f"style guide saved to memory (#42) for {person_name}"

    monkeypatch.setattr(wta, "_run_agent_pass", fake_agent)
    monkeypatch.setattr(wta, "_run_llm_pass", fake_llm)
    monkeypatch.setattr(wta, "_save_style_guide", fake_save)
    # Bypass merge LLM — exercise merge with both passes present via fake_llm
    # already returning a merged-shaped doc; keep real _merge_passes but stub
    # its inner LLM merge by making second _run_llm_pass call return merge text.
    # Simpler: stub _merge_passes to concatenate.
    def fake_merge(pass_a, pass_b, stats_table, person_name, chat_excerpt, caveats):
        return (
            f"# Communication analysis: you ↔ {person_name}\n\n"
            f"{stats_table}\n\n"
            f"{pass_a}\n\n---\n\n{pass_b}\n\n"
            f"## Pass disagreements & gaps resolved\n"
            f"Both passes agree the user is brief and casual with {person_name}.\n\n"
            f"## STYLE GUIDE\n"
            f"- Tone: casual and brief with {person_name}\n"
            f"- Vocabulary: hey, on it, yeah, thanks\n"
            f"- Punctuation: often no terminal period on short replies\n"
            f"- Message length: under ~12 words\n"
            f"- Opening: hey\n"
            f"- Closing: thanks! / sounds good\n"
        )

    monkeypatch.setattr(wta, "_merge_passes", fake_merge)
    return mem_calls


def _write_txt(path: Path, contact: str = "Franz", user: str = "Harsh") -> Path:
    path.write_text(_build_chat(user=user, contact=contact), encoding="utf-8")
    return path


def _write_zip(path: Path, contact: str = "Franz", user: str = "Harsh") -> Path:
    chat = _build_chat(user=user, contact=contact)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("_chat.txt", chat)
    return path


# ---------------------------------------------------------------------------
# Unit: parse / identify / stats
# ---------------------------------------------------------------------------


def test_parse_ios_multiline_system_and_media():
    raw = _build_chat()
    msgs = _parse_chat(raw)
    assert len(msgs) > 10
    assert any(m["is_system"] for m in msgs)
    assert any(m["is_media"] for m in msgs)
    # Multiline continuation attached
    assert any("continuation of my previous message" in m["text"] for m in msgs)


def test_identify_senders_with_person_name():
    msgs = _parse_chat(_build_chat(contact="Franz", user="Harsh"))
    user, contact, err, caveats = _identify_senders(msgs, "Franz", None)
    assert err is None
    assert user == "Harsh"
    assert contact == "Franz"
    # Long contact-only streak should raise misattribution caveat
    assert any("misattribution" in c.lower() or "multi-device" in c.lower() for c in caveats)


def test_identify_senders_ambiguous_without_names():
    msgs = _parse_chat(_build_chat(contact="Alice", user="Bob"))
    user, contact, err, caveats = _identify_senders(msgs, "the contact", None)
    assert err is not None
    assert "cannot tell" in err.lower() or "ambiguous" in err.lower()


def test_stats_include_latency_and_punct():
    msgs = _parse_chat(_build_chat())
    stats = _compute_stats(msgs, "Harsh", "Franz")
    assert stats["total_messages"] > 0
    assert stats["user"]["message_count"] > 0
    assert "period" in stats["user"]["ending_punct"] or "none" in stats["user"]["ending_punct"]
    table = _format_stats_table(stats)
    assert "Objective statistics" in table
    assert "response latency" in table.lower() or "Response latency" in table


# ---------------------------------------------------------------------------
# Concrete request 1: Franz zip in Downloads-like folder, save memory
# ---------------------------------------------------------------------------


def test_concrete_franz_zip_downloads_and_remember(tmp_path, fake_passes):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    out = tmp_path / "Documents"
    out.mkdir()
    zpath = downloads / "WhatsApp Chat with Franz.zip"
    _write_zip(zpath, contact="Franz", user="Harsh")

    result = _whatsapp_tone_analysis(
        file_path=str(zpath),
        person_name="Franz",
        context="he's my client, investor-funded, ~2 years, sometimes slow on payments",
        save_to_memory=True,
        output_dir=str(out),
    )
    assert not result.startswith("error:"), result
    assert "Franz" in result
    assert "Report:" in result
    assert str(out) in result
    assert "Memory:" in result
    assert "saved to memory" in result.lower()
    # Report file written
    reports = list(out.glob("whatsapp_tone_Franz_*.md"))
    assert len(reports) == 1
    body = reports[0].read_text(encoding="utf-8")
    assert "STYLE GUIDE" in body
    assert "Objective statistics" in body
    assert fake_passes and fake_passes[0]["person"] == "Franz"


# ---------------------------------------------------------------------------
# Concrete request 2: Anurag export, save style guide
# ---------------------------------------------------------------------------


def test_concrete_anurag_export_save_style_guide(tmp_path, fake_passes):
    export = tmp_path / "chat_anurag.txt"
    _write_txt(export, contact="Anurag", user="Harsh")
    out = tmp_path / "out"
    out.mkdir()

    result = _whatsapp_tone_analysis(
        file_path=str(export),
        person_name="Anurag",
        save_to_memory=True,
        output_dir=str(out),
    )
    assert not result.startswith("error:"), result
    assert "Anurag" in result
    assert "saved to memory" in result.lower()
    reports = list(out.glob("whatsapp_tone_Anurag_*.md"))
    assert reports
    assert "STYLE GUIDE" in reports[0].read_text(encoding="utf-8")
    assert fake_passes[-1]["person"] == "Anurag"


# ---------------------------------------------------------------------------
# Concrete request 3: generic export — tone, punctuation, timing, everything
# ---------------------------------------------------------------------------


def test_concrete_generic_export_full_profile(tmp_path, fake_passes):
    export = tmp_path / "_chat.txt"
    _write_txt(export, contact="Sam", user="Harsh")
    out = tmp_path / "docs"
    out.mkdir()

    result = _whatsapp_tone_analysis(
        file_path=str(export),
        # person_name omitted → default 'the contact' but we need disambiguation
        # so pass person_name matching contact label
        person_name="Sam",
        save_to_memory=False,
        output_dir=str(out),
    )
    assert not result.startswith("error:"), result
    assert "Headline findings:" in result
    assert "style guide not saved" in result.lower()
    reports = list(out.glob("whatsapp_tone_*.md"))
    assert reports
    body = reports[0].read_text(encoding="utf-8")
    # Report must cover tone / punctuation / timing dimensions via stats + analysis
    assert "punctuation" in body.lower() or "Punctuation" in body
    assert "latency" in body.lower() or "timing" in body.lower() or "Active hours" in body
    assert "STYLE GUIDE" in body


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_empty_chat_error(tmp_path):
    p = tmp_path / "empty.txt"
    p.write_text("\n\n", encoding="utf-8")
    result = _whatsapp_tone_analysis(file_path=str(p), person_name="X")
    assert result.startswith("error:")
    assert "empty" in result.lower() or "parse" in result.lower()


def test_unparseable_format_error(tmp_path):
    p = tmp_path / "not_wa.txt"
    p.write_text("this is not a whatsapp export\njust prose\n", encoding="utf-8")
    result = _whatsapp_tone_analysis(file_path=str(p), person_name="X")
    assert result.startswith("error:")
    assert "parse" in result.lower()


def test_missing_file_error():
    result = _whatsapp_tone_analysis(
        file_path="/tmp/does_not_exist_wa_tone_xyz.zip",
        person_name="Franz",
    )
    assert result.startswith("error:")
    assert "no such file" in result.lower()


def test_action_enum_analyze_only():
    assert _VALID_ACTIONS == frozenset({"analyze"})


def test_resolve_source_auto_local_export():
    assert _resolve_source("auto", None) == "local"
    assert _resolve_source("auto", "") == "local"
    assert _resolve_source("auto", "/tmp/chat.zip") == "export"
    assert _resolve_source("local", "/tmp/chat.zip") == "local"
    assert _resolve_source("export", "/tmp/chat.zip") == "export"
    assert _resolve_source("export", None).startswith("error:")
    assert _resolve_source("bogus", None).startswith("error:")
    assert _VALID_SOURCES == frozenset({"auto", "local", "export"})


def test_match_local_chat_prefers_exact_name():
    chats = [
        {"partner_name": "Francis", "jid": "1@s.whatsapp.net", "message_count": 10},
        {"partner_name": "Franz", "jid": "2@s.whatsapp.net", "message_count": 50},
        {"partner_name": "Fran", "jid": "3@s.whatsapp.net", "message_count": 5},
    ]
    hit = _match_local_chat("Franz", chats)
    assert hit is not None
    assert hit["jid"] == "2@s.whatsapp.net"


def test_local_messages_to_chat_maps_me_and_media():
    raw = [
        {
            "sender": "me",
            "is_from_me": True,
            "timestamp": "2024-06-01T12:00:00Z",
            "text": "hey",
            "message_type": "text",
        },
        {
            "sender": "Franz",
            "is_from_me": False,
            "timestamp": "2024-06-01T12:01:00Z",
            "text": "",
            "message_type": "image",
        },
        {
            # Opaque Desktop push-name blob — must map to contact fallback
            "sender": "CI+3mtAGIABIAZABAPABAtgCiLKQmbW6lAM=",
            "is_from_me": False,
            "timestamp": "2024-06-01T12:02:00Z",
            "text": "Hi there",
            "message_type": "text",
        },
    ]
    msgs = _local_messages_to_chat(raw, "Franz")
    assert msgs[0]["sender"] == "me"
    assert msgs[0]["ts"] is not None
    assert msgs[1]["is_media"] is True
    assert "omitted" in msgs[1]["text"].lower()
    assert msgs[2]["sender"] == "Franz"
    user, contact, err, _ = _identify_senders(msgs, "Franz", "me")
    assert err is None
    assert user == "me"
    assert contact == "Franz"


def test_local_source_via_whatsapp_local(tmp_path, fake_passes, monkeypatch):
    """No file_path → list_chats + paginated get_chat_history via registry.execute."""
    out = tmp_path / "Documents"
    out.mkdir()

    calls: list[dict] = []

    def fake_execute(name, arguments, cancel_event=None):
        assert name == "whatsapp_local"
        calls.append(dict(arguments))
        action = arguments["action"]
        if action == "list_chats":
            return json.dumps(
                {
                    "chat_count": 2,
                    "chats": [
                        {
                            "partner_name": "Other",
                            "jid": "111@s.whatsapp.net",
                            "message_count": 3,
                            "kind": "direct",
                        },
                        {
                            "partner_name": "Franz",
                            "jid": "18765926971@s.whatsapp.net",
                            "message_count": 4,
                            "kind": "direct",
                        },
                    ],
                }
            )
        if action == "get_chat_history":
            assert arguments.get("chat_jid") == "18765926971@s.whatsapp.net"
            assert arguments.get("limit", 0) >= 4
            return json.dumps(
                {
                    "chat": {
                        "partner_name": "Franz",
                        "jid": "18765926971@s.whatsapp.net",
                        "message_count": 4,
                        "kind": "direct",
                    },
                    "message_count_returned": 4,
                    "message_count_total": 4,
                    "messages": [
                        {
                            "sender": "Franz",
                            "is_from_me": False,
                            "timestamp": "2025-01-10T10:00:00Z",
                            "text": "Hi Harsh, hope you're well.",
                            "message_type": "text",
                        },
                        {
                            "sender": "me",
                            "is_from_me": True,
                            "timestamp": "2025-01-10T10:05:00Z",
                            "text": "hey",
                            "message_type": "text",
                        },
                        {
                            "sender": "Franz",
                            "is_from_me": False,
                            "timestamp": "2025-01-11T09:00:00Z",
                            "text": "When can we expect payment?",
                            "message_type": "text",
                        },
                        {
                            "sender": "me",
                            "is_from_me": True,
                            "timestamp": "2025-01-11T09:30:00Z",
                            "text": "on it",
                            "message_type": "text",
                        },
                    ],
                }
            )
        return "error: unexpected action"

    monkeypatch.setattr(wta, "_execute", fake_execute)

    result = _whatsapp_tone_analysis(
        person_name="Franz",
        save_to_memory=False,
        output_dir=str(out),
        source="auto",
    )
    assert not result.startswith("error:"), result
    assert "local" in result.lower()
    assert "Franz" in result
    assert any(c.get("action") == "list_chats" for c in calls)
    assert any(c.get("action") == "get_chat_history" for c in calls)
    reports = list(out.glob("whatsapp_tone_Franz_*.md"))
    assert reports
    body = reports[0].read_text(encoding="utf-8")
    assert "Local coverage" in body or "local WhatsApp" in body.lower()
    assert "STYLE GUIDE" in body
    assert "Objective statistics" in body


def test_local_requires_person_name(monkeypatch):
    monkeypatch.setattr(
        wta,
        "_execute",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call")),
    )
    result = _whatsapp_tone_analysis(source="local", save_to_memory=False)
    assert result.startswith("error:")
    assert "person_name" in result.lower()


def test_export_source_still_requires_file():
    result = _whatsapp_tone_analysis(
        person_name="Franz",
        source="export",
        save_to_memory=False,
    )
    assert result.startswith("error:")
    assert "file_path" in result.lower()


def test_fallback_when_agent_pass_fails(tmp_path, monkeypatch):
    """If deep-read pass fails, still deliver a report from the LLM pass."""
    export = tmp_path / "_chat.txt"
    _write_txt(export, contact="Franz", user="Harsh")
    out = tmp_path / "out"
    out.mkdir()

    monkeypatch.setattr(
        wta,
        "_run_agent_pass",
        lambda *a, **k: (None, "error: deep-read pass failed: timeout"),
    )

    def fake_llm(prompt, chat_excerpt):
        return (
            "## STYLE GUIDE\n- Tone: brief\n- Punctuation: sparse periods\n",
            None,
        )

    monkeypatch.setattr(wta, "_run_llm_pass", fake_llm)
    monkeypatch.setattr(
        wta,
        "_save_style_guide",
        lambda person, guide: "style guide saved to memory (#7)",
    )

    # Use real merge — one pass only path
    result = _whatsapp_tone_analysis(
        file_path=str(export),
        person_name="Franz",
        save_to_memory=True,
        output_dir=str(out),
    )
    assert not result.startswith("error:"), result
    assert "Report:" in result
    assert "fallback" in result.lower() or list(out.glob("*.md"))
    body = list(out.glob("*.md"))[0].read_text(encoding="utf-8")
    assert "STYLE GUIDE" in body
    assert "unavailable" in body.lower() or "surviving pass" in body.lower() or "STYLE GUIDE" in body


def test_cancel_returns_cancelled(tmp_path, monkeypatch):
    export = tmp_path / "_chat.txt"
    _write_txt(export)
    ev = MagicMock()
    ev.is_set.return_value = True
    result = _whatsapp_tone_analysis(
        file_path=str(export),
        person_name="Franz",
        cancel_event=ev,
    )
    assert result == "(cancelled)"
