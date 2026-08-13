"""Voice-mode conciseness comes from prompt guidance, not truncation.

A previous commit (49e7d53) enforced short spoken replies with a deterministic
character-count trim in tts.speak(). That was reworked: the conversational
style now comes entirely from instructing the model at prompt time (voice mode
only), and the model's output is spoken as-is, however long it turns out to
be. These tests pin that: voice mode carries the style guidance and no
character-count/hard-cutoff language, and text mode (CLI/TUI) is untouched.
"""

from orchestrator.system_prompt import load_system_prompt


def test_voice_prompt_asks_for_conversational_style():
    prompt = load_system_prompt(voice=True)
    lowered = prompt.lower()
    assert "conversational" in lowered
    assert "concise" in lowered or "short" in lowered
    # The "two people talking" framing, not a document/report.
    assert "talk" in lowered


def test_voice_prompt_has_no_hard_character_limit():
    prompt = load_system_prompt(voice=True)
    lowered = prompt.lower()
    # No leftover char-budget/hard-cutoff language from the old trimmer.
    assert "600 characters" not in lowered
    assert "hard cutoff" not in lowered
    assert "voice_max_spoken_chars" not in lowered


def test_text_mode_prompt_has_no_voice_style_guidance():
    """CLI/TUI (voice=False) must stay exactly as descriptive/long-form as
    before — no conversational-brevity instructions leak into it."""
    prompt = load_system_prompt(voice=False)
    lowered = prompt.lower()
    assert "respond conversationally" not in lowered
    assert "read aloud" not in lowered
    assert "spoken reply" not in lowered


def test_voice_addendum_is_additive_to_the_base_prompt():
    # Don't compare the two prompts verbatim: each call re-stamps the current
    # datetime (down to the second), so two separate calls can differ by a
    # tick and make a naive prefix comparison flaky. Instead confirm a
    # base-prompt-only marker is present in both, and voice adds real content.
    base = load_system_prompt(voice=False)
    voice = load_system_prompt(voice=True)
    marker = "You operate your own tools"
    assert marker in base
    assert marker in voice
    assert len(voice) > len(base)
