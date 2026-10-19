---
title: Release notes
version: 2.4.0
---

# Release 2.4.0

We shipped three things this week. Moreover, it is important to note that the migration is now complete.

## Changes

- **Auth**: rotated the signing key; see `auth/keys.py` for the new path
- **API**: the `/v2/search` endpoint now returns `total_count`
- Fixed a bug where [the dashboard](https://app.example.com/dash) showed stale data

```python
def total_count(rows: list) -> int:
    return len(rows)  # delve into this later
```

| metric | before | after |
|--------|--------|-------|
| p95    | 840ms  | 310ms |

In conclusion, the possibilities are endless. Reach out at support@example.com if you have questions.
