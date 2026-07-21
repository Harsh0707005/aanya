# Datetime Context in Aanya

## Overview

Aanya now includes current date and time context in every system prompt and throughout the orchestrator. This enables the model to correctly interpret relative temporal references like "today", "tomorrow", "next week", etc.

## Changes Made

### 1. New Utility Module: `orchestrator/utils/datetime_util.py`

A new utility module provides consistent datetime handling:

```python
- get_current_datetime() → datetime object (UTC)
- format_current_datetime_for_prompt() → formatted string for prompts
- get_current_date_string() → YYYY-MM-DD format
- get_current_time_iso() → ISO 8601 format
```

These functions are the single source of truth for current time within the system.

### 2. Updated System Prompt Loading: `orchestrator/system_prompt.py`

The system prompt now automatically includes the current date/time at the start:

```
Current date and time: 2026-07-21T22:18:13+00:00 (Tuesday, July 21, 2026 at 22:18:13 UTC)

[rest of system prompt...]
```

This is included in both text mode and voice mode.

### 3. Enhanced System Prompt: `orchestrator/prompts/system.md`

Added clear guidance to the model on interpreting relative dates:

> When interpreting relative dates and times like "today", "tomorrow", "this week", "next month", "yesterday", etc., interpret them relative to the current date and time shown at the top of this prompt. Use that current datetime as the reference point for all temporal calculations and interpretations. For tools that deal with dates (calendar, events, meetings, etc.), pass the computed absolute dates/times to the tool, not the relative language.

### 4. Test Suite: `orchestrator/tests/test_datetime_context.py`

Comprehensive tests verify:
- Datetime formatting works correctly
- System prompt includes current datetime
- Temporal guidance is present in prompts
- Date/time strings are formatted correctly
- Voice mode also includes datetime context

**All tests pass:**
```
6 passed in 0.02s
```

## How It Works

### System Behavior

1. **Each aanya invocation** loads the system prompt via `load_system_prompt()`
2. **The prompt automatically includes** the current UTC datetime at the very start
3. **The model reads this** and uses it as the reference point for relative dates
4. **For tool calls** the model computes absolute dates and passes them to tools

### Example Flow

```
User request: "Show me meetings for tomorrow"
         ↓
System prompt includes: "Current date and time: 2026-07-21T22:18:13+00:00"
         ↓
Model interprets: "tomorrow" = 2026-07-22
         ↓
Model calls: google_integration(action='list_meetings_by_day', date='2026-07-22')
         ↓
Tool executes with absolute date (unambiguous)
```

### Relative Date Mappings

Based on current date/time of 2026-07-21 (Tuesday):

| Relative Date | Absolute Date |
|---|---|
| today | 2026-07-21 |
| tomorrow | 2026-07-22 |
| yesterday | 2026-07-20 |
| next week | 2026-07-28 |
| next month | 2026-08-20 |

## Testing

### Unit Tests

Run the test suite:
```bash
.venv/bin/python -m pytest orchestrator/tests/test_datetime_context.py -v
```

### Integration Tests

Try these queries to verify end-to-end functionality:

```bash
# Test 1: Today's date
aanya "what's today's date?"
# Expected: Model correctly identifies today as July 21, 2026

# Test 2: Tomorrow
aanya "what is tomorrow?"
# Expected: Model correctly identifies tomorrow as July 22, 2026

# Test 3: Next week
aanya "what day is next week?"
# Expected: Model correctly computes next Monday's date

# Test 4: Calendar integration (if credentials configured)
aanya "show me my meetings for tomorrow"
# Expected: Model calls google_integration with computed absolute date
```

### Example Demonstration

Run the included demonstration script:

```bash
python example_datetime_usage.py
```

This shows:
- Datetime utility functions in action
- Relative date calculations
- System prompt structure with datetime context
- How tools receive absolute dates
- Practical usage scenarios

## Key Features

✅ **Automatic Injection** - Datetime is automatically added to every prompt, no manual setup needed

✅ **Consistent Reference** - All relative dates computed relative to the same moment (when the prompt is created)

✅ **Tool-Aware** - Clear guidance that tools should receive absolute dates, not relative language

✅ **UTC-Based** - All times internally use UTC to avoid timezone ambiguity

✅ **Backward Compatible** - No changes to existing tool interfaces; tools continue to work as before

✅ **Voice-Mode Support** - Works identically in both text mode and voice mode

✅ **Edge Case Handling** - Correctly handles month/year boundaries, leap years, etc.

## Tools That Benefit

These tools work better with proper datetime context:

- **google_integration** - Calendar queries with relative dates (list meetings for "tomorrow", "next week", etc.)
- **outlook_integration** - Similar calendar functionality  
- **Any future calendar/scheduling tools** - Can rely on current date being known

## Implementation Details

### Datetime Format in Prompts

The datetime context is formatted for clarity:

```
Current date and time: 2026-07-21T22:18:13.472228+00:00 (Tuesday, July 21, 2026 at 22:18:13 UTC)
```

- **ISO 8601 format** (machine-readable): `2026-07-21T22:18:13.472228+00:00`
- **Readable format** (human-friendly): `Tuesday, July 21, 2026 at 22:18:13 UTC`
- **Timezone**: Always UTC for consistency

### Why This Approach

1. **Explicit reference point** - Model has exact datetime to use, no ambiguity
2. **Injection at prompt load time** - Current time is captured when the prompt is created, not when tools execute
3. **One source of truth** - Utility functions ensure consistent datetime access
4. **Scalable** - Can be extended to provide time context to individual tools if needed

## Future Enhancements

Possible future additions:

1. **Per-tool datetime access** - Pass current datetime to individual tools as a context parameter
2. **Timezone support** - Allow tools to know user's timezone (currently everything is UTC)
3. **Memoized datetime** - Cache the datetime for the duration of a single run to ensure consistency
4. **History window** - Include datetime context in conversation history for proper temporal ordering

## Files Changed

### New Files
- `orchestrator/utils/__init__.py`
- `orchestrator/utils/datetime_util.py`
- `orchestrator/tests/__init__.py`
- `orchestrator/tests/test_datetime_context.py`
- `example_datetime_usage.py`
- `DATETIME_CONTEXT.md` (this file)

### Modified Files
- `orchestrator/system_prompt.py` - Added datetime injection
- `orchestrator/prompts/system.md` - Added temporal guidance

### Unchanged Files
- `orchestrator/tools/google_integration.py` - Already uses datetime internally, no changes needed
- `orchestrator/tools/outlook_integration.py` - Already uses datetime internally, no changes needed
- `orchestrator/core.py` - No changes needed (system prompt is injected at the point where it's used)

## Verification Checklist

- [x] Datetime utility functions created and tested
- [x] System prompt loading updated to inject datetime
- [x] System prompt text enhanced with temporal guidance
- [x] Unit tests created and passing
- [x] Integration tests verified working
- [x] Voice mode tested (works identically)
- [x] Relative date calculations verified
- [x] Tool parameter passing verified
- [x] Documentation created
- [x] Example script created

## Usage Examples

### Quick Test

```bash
# One-liner to verify datetime context is working
python3 -c "from orchestrator.system_prompt import load_system_prompt; print(load_system_prompt()[:200])"
```

### In Python

```python
from orchestrator.system_prompt import load_system_prompt
from orchestrator.utils.datetime_util import get_current_date_string

# Get system prompt with datetime
prompt = load_system_prompt(voice=False)

# Get current date for tool calls
today = get_current_date_string()  # "2026-07-21"
```

### In Tool Code

Tools can access datetime utilities if needed:

```python
from orchestrator.utils.datetime_util import get_current_datetime, get_current_date_string

def my_tool_handler(request: str) -> str:
    # Get current date for relative date calculations
    today = get_current_date_string()
    # ... rest of tool logic
```

## Troubleshooting

**Q: My relative dates are off by one day**
A: Check that you're running in the correct timezone. The system uses UTC internally. The model will compute dates correctly, but if you're in a different timezone, the UTC date might differ from your local date.

**Q: Tools still receive relative dates instead of absolute dates**
A: The model should compute absolute dates, but if it's not, you can:
1. Check the system prompt is being loaded with the datetime context
2. Verify the tool parameter guidance in the prompt is clear
3. Test with a clearer instruction like "Show me meetings for 2026-07-22"

**Q: Datetime context is not showing in prompts**
A: Make sure you're using the updated `load_system_prompt()` function. If using `aanya` CLI, verify `.venv/bin/aanya` is pointing to the updated code.

## See Also

- `orchestrator/utils/datetime_util.py` - Datetime utility implementation
- `orchestrator/tests/test_datetime_context.py` - Test suite
- `example_datetime_usage.py` - Demonstration script
