# Security

aanya can act on a person's computer and accounts, so security reports matter a lot.

## Reporting a problem

Please **do not open a public issue** for a security problem. Use GitHub's private vulnerability reporting on this repository (Security → Report a vulnerability), or email hello@doitaanya.com.

Include what you found, how to reproduce it and what an attacker could do with it. You'll get a reply within a few days.

## Scope

Especially welcome:

- ways to make aanya take an outward action (send, pay, delete, publish) without the confirmation step
- prompt injection from web pages, emails or files that leads to real actions
- one user reading or acting on another user's data on a shared server
- escaping the coding-agent sandbox
- leaking keys, tokens or credentials

## Running your own server

- Keep `.env` private and never commit it.
- Set a long random `AANYA_API_TOKEN` and, in production, `AANYA_VAULT_KEY`.
- Put the API behind HTTPS (the `deploy/` Caddy config does this).
