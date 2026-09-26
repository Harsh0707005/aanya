# Auth lockout (`AANYA_AUTH_LOCKOUT`)

The API has an auth-failure lockout: after `_MAX_AUTH_FAILURES` (5) bad
attempts from one key (IP, or IP/email for `/auth/login` and `/auth/signup`),
that key is locked for `_AUTH_LOCKOUT_SECONDS` (900s) and gets **429** with a
`Retry-After` header.

It is controlled by one environment variable:

| Variable | Default | Effect |
|---|---|---|
| `AANYA_AUTH_LOCKOUT` | **off** | `1` / `true` / `yes` / `on` enables it. Absent, empty, `0`, `false`, `no`, `off` = disabled. |

The variable is read at call time (`server._auth_lockout_enabled()`), not at import.

## What changes when it is off (the default)

- No endpoint returns **429**, and no response carries `Retry-After` — this
  covers bearer-token auth, `/auth/login`, `/auth/signup`, `/auth/logout`,
  the admin endpoints and the device endpoints. All of them go through
  `server._check_lockout` / `server._record_auth_failure`, which are no-ops.
- Nothing is recorded: `_auth_failures` and `_locked_until` stay empty.
- A wrong, stale or expired session/master token is a clean **401**.
- A missing token is still a plain 401, as before.

## Turning it back on

Add `AANYA_AUTH_LOCKOUT=1` to `.env` and restart the server. With it on,
behaviour is exactly the original lockout: valid credentials are never
rate-limited, only a *presented-but-wrong* token or failed login counts.

## Security tradeoff — read this

**With the lockout off, this public, shell-capable API has no brute-force
protection.** Anyone can try tokens against it an unlimited number of times,
and anyone who knows a user's email address can hammer `/auth/login`
with password guesses without limit. Nothing slows them down or blocks them.
Only strong random tokens and strong passwords stand in the way. If the server
is reachable from the internet and you have not put some other rate limit in
front of it (e.g. at the reverse proxy), enable the lockout.
