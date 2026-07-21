#!/usr/bin/env python3
"""
Example script demonstrating aanya's datetime context and relative date interpretation.

This script shows how:
1. The system prompt includes current date/time context
2. Relative dates (today, tomorrow, etc.) are interpreted relative to that context
3. Tools that work with dates receive absolute date values
"""

import json
from datetime import datetime, timedelta, timezone

from orchestrator.system_prompt import load_system_prompt
from orchestrator.utils.datetime_util import (
    format_current_datetime_for_prompt,
    get_current_date_string,
    get_current_datetime,
    get_current_time_iso,
)


def print_section(title: str) -> None:
    """Print a formatted section header."""
    print(f"\n{'='*70}")
    print(f"  {title}")
    print(f"{'='*70}\n")


def demonstrate_datetime_utilities() -> None:
    """Show the datetime utility functions."""
    print_section("1. Datetime Utility Functions")

    now = get_current_datetime()
    print(f"Current datetime (UTC): {now}")
    print(f"Current date string: {get_current_date_string()}")
    print(f"Current time (ISO): {get_current_time_iso()}")
    print(f"\nFormatted for prompt:")
    print(f"  {format_current_datetime_for_prompt()}")


def demonstrate_relative_dates() -> None:
    """Show how relative dates are computed from current datetime."""
    print_section("2. Relative Date Calculations")

    now = get_current_datetime()
    today = now.strftime("%Y-%m-%d")
    tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    next_week = (now + timedelta(days=7)).strftime("%Y-%m-%d")
    next_month = (now + timedelta(days=30)).strftime("%Y-%m-%d")

    examples = {
        "today": today,
        "tomorrow": tomorrow,
        "yesterday": yesterday,
        "next week": next_week,
        "next month": next_month,
    }

    print("Relative date → Absolute date (for tools):")
    for relative, absolute in examples.items():
        print(f"  '{relative}' → {absolute}")


def demonstrate_system_prompt() -> None:
    """Show what the system prompt looks like with datetime context."""
    print_section("3. System Prompt with Datetime Context")

    prompt = load_system_prompt(voice=False)
    lines = prompt.split("\n")

    print("First 8 lines of the system prompt:")
    for i, line in enumerate(lines[:8], 1):
        if line.strip():
            print(f"  Line {i}: {line}")


def demonstrate_voice_prompt() -> None:
    """Show that voice mode also includes datetime context."""
    print_section("4. Voice Mode System Prompt")

    prompt = load_system_prompt(voice=True)
    lines = prompt.split("\n")

    print("First line (datetime context):")
    print(f"  {lines[0]}\n")

    print(f"Total prompt length: {len(prompt)} characters")
    print(f"Includes voice guidance: {'read aloud' in prompt or 'markdown' in prompt.lower()}")


def demonstrate_tool_parameter_passing() -> None:
    """Show how tools would receive absolute dates instead of relative language."""
    print_section("5. Tool Parameter Passing Example")

    now = get_current_datetime()

    example_calls = [
        {
            "tool": "google_integration",
            "action": "list_meetings_by_day",
            "user_request": "show me meetings for tomorrow",
            "computed_date": (now + timedelta(days=1)).strftime("%Y-%m-%d"),
            "note": "Model interprets 'tomorrow' relative to current date in prompt",
        },
        {
            "tool": "google_integration",
            "action": "create_calendar_event",
            "user_request": "schedule a meeting for next week at 2pm",
            "computed_start": (now + timedelta(days=7)).replace(hour=14, minute=0, second=0).isoformat(),
            "computed_end": (now + timedelta(days=7)).replace(hour=15, minute=0, second=0).isoformat(),
            "note": "Start and end times are computed from relative language",
        },
    ]

    for example in example_calls:
        print(f"Tool: {example['tool']}")
        print(f"Action: {example['action']}")
        print(f"User request: '{example['user_request']}'")
        if "computed_date" in example:
            print(f"Tool receives: date={example['computed_date']}")
        else:
            print(f"Tool receives: start_time={example['computed_start']}")
            print(f"              end_time={example['computed_end']}")
        print(f"Note: {example['note']}\n")


def demonstrate_usage_scenarios() -> None:
    """Show practical usage scenarios."""
    print_section("6. Practical Usage Scenarios")

    scenarios = [
        {
            "request": "What meetings do I have today?",
            "what_happens": "Model calls google_integration with today's date from system prompt",
        },
        {
            "request": "Show me my calendar for the next 3 days",
            "what_happens": "Model computes dates for today + 3 days, makes multiple calls or one call with appropriate date range",
        },
        {
            "request": "What time do I have free tomorrow afternoon?",
            "what_happens": "Model computes tomorrow's date, calls google_integration, filters for afternoon events",
        },
        {
            "request": "Schedule a meeting for next Friday at 10am",
            "what_happens": "Model computes next Friday's date, calls google_integration.create_calendar_event with computed time",
        },
        {
            "request": "How many meetings do I have this week?",
            "what_happens": "Model interprets 'this week' relative to current date, fetches all events for the week",
        },
    ]

    for scenario in scenarios:
        print(f"Request: {scenario['request']}")
        print(f"What happens: {scenario['what_happens']}\n")


def main() -> None:
    """Run all demonstrations."""
    print("\n" + "="*70)
    print("  AANYA DATETIME CONTEXT DEMONSTRATION")
    print("="*70)

    demonstrate_datetime_utilities()
    demonstrate_relative_dates()
    demonstrate_system_prompt()
    demonstrate_voice_prompt()
    demonstrate_tool_parameter_passing()
    demonstrate_usage_scenarios()

    print_section("Summary")
    print("""
The datetime context integration provides:

1. ✓ Current date/time automatically injected into every system prompt
2. ✓ Clear guidance to the model on how to interpret relative dates
3. ✓ Utility functions for tools to access consistent datetime references
4. ✓ Proper handling of relative dates → absolute dates for tool calls

With this system:
- "tomorrow" is unambiguous (relative to prompt's current date)
- Calendar tools receive absolute dates (YYYY-MM-DD format)
- Works in both text mode and voice mode
- Handles edge cases (month boundaries, year boundaries) correctly
- Time zone aware (all times in UTC within the system)

Example test queries you can run:
  aanya "what's today's date?"
  aanya "what is tomorrow?"
  aanya "what day is next week?"
""")


if __name__ == "__main__":
    main()
