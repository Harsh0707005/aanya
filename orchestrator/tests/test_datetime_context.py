"""Tests for datetime context injection in system prompts."""

import re
from datetime import datetime, timezone

from orchestrator.system_prompt import load_system_prompt
from orchestrator.utils.datetime_util import (
    format_current_datetime_for_prompt,
    get_current_date_string,
    get_current_time_iso,
)


def test_format_current_datetime_for_prompt():
    """Test that current datetime is formatted correctly for prompts (local TZ)."""
    result = format_current_datetime_for_prompt()
    assert "Current date and time:" in result
    # Local timezone-aware ISO offset (e.g. +05:30 / +00:00), not hardcoded UTC
    assert re.search(r"[+-]\d{2}:\d{2}", result), "should include a local UTC offset"
    # Should have ISO format and readable format
    assert "T" in result  # ISO 8601 has T
    assert "at" in result  # Readable format has "at"


def test_system_prompt_includes_current_datetime():
    """Test that system prompt includes current datetime context."""
    prompt = load_system_prompt(voice=False)
    assert "Current date and time:" in prompt
    # Check for ISO format
    iso_pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    assert re.search(iso_pattern, prompt), "System prompt should contain ISO datetime"


def test_system_prompt_includes_temporal_guidance():
    """Test that system prompt includes guidance on interpreting relative dates."""
    prompt = load_system_prompt(voice=False)
    assert "relative" in prompt.lower() or "tomorrow" in prompt.lower() or "today" in prompt.lower()
    assert "current date" in prompt.lower() or "current time" in prompt.lower()


def test_get_current_date_string():
    """Test that date string is formatted correctly."""
    date_str = get_current_date_string()
    assert re.match(r"\d{4}-\d{2}-\d{2}", date_str), "Date should be YYYY-MM-DD"


def test_get_current_time_iso():
    """Test that ISO time string is formatted correctly."""
    time_iso = get_current_time_iso()
    assert "T" in time_iso, "ISO format should contain T"
    # Should be parseable as ISO format
    datetime.fromisoformat(time_iso.replace("Z", "+00:00"))


def test_voice_prompt_includes_datetime():
    """Test that voice mode also includes current datetime context."""
    prompt = load_system_prompt(voice=True)
    assert "Current date and time:" in prompt
    # Voice should include both base system prompt and voice addendum
    assert "short sentence" in prompt.lower() or "markdown" in prompt.lower() or "read aloud" in prompt.lower()
