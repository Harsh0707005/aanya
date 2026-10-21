# First-run setup ("Set up aanya")

A six-step, full-window setup shown **once per signed-in person**: the first
time an account signs in on a Mac (a fresh install, or a new account on an old
profile). Every step can be skipped; the whole thing can be re-run from the
**aanya menu → Set Up aanya…** or **Settings → Set up aanya again**.

| step | what happens |
| --- | --- |
| Welcome | who aanya is, in three lines; "Set me up" or skip |
| What you need | pick any of eight areas (email, documents, coding, team chat, customers, research, the Mac, schedules); saved as one memory about the person |
| Your apps | eight connectable apps, ordered by the picks, from the same `/connectors/apps` list the Connectors tab uses; Connect opens the sign-in in the browser and the row flips to Connected when it lands |
| Voice & screen | a switch that turns voice on (`voiceNotch`), the microphone status with an Allow button, the Screen Recording status with a System Settings button, and a button to open aanya's own browser |
| How she works | four cards: background work, asking before anything irreversible, visible memory, teaching by demonstration |
| Ready | a recap pill, three starter prompts chosen from the picks and the apps that actually got connected; one click opens a new chat with the words ready to send |

Shaped after the setups people already know (Raycast: the one essential thing
first, permissions second, revisitable; Claude's getting-started: connect apps
first, access optional; Linear/Notion: one question that shapes what follows).

## Who gets it, and when

`lib/onboarding-state.js` (pure, unit-tested) owns the rule; the state lives in
`onboarding-state.json` next to `settings.json`, keyed by person
(`user:<id>`, `email:<address>`, or `legacy` for the master-token mode):

| state | what happens |
| --- | --- |
| never shown to this person | shown, counted as show 1 |
| shown, but neither finished nor skipped (quit half-way) | shown again, up to 3 times |
| finished or skipped | nothing — final for that person |
| another account signs in on the same Mac | that person gets their own setup |

When setup shows, the version "what's new" walkthrough stays out of the way
for that launch.

## Pieces

- `renderer/onboarding.js` — the overlay (built once as a sibling of `#app`,
  which is made `inert` while it is up), the steps, the connect poller (shared
  `AanyaConnectorApps.createConnectPoller`), permissions, finishing.
- `renderer/onboarding-model.js` — pure decisions: the steps, the interests
  and their apps/prompts, `rankApps`, `starterPrompts`, `interestsSentence`.
- `renderer/onboarding.css` — one colour of its own, the brand mark's orange,
  spent on the current step, a chosen tile and a connected tick.
- `main.js` — `onboarding:get` / `onboarding:mark` (the decision and the
  record), `permissions:get` / `permissions:askMic` / `permissions:openSettings`
  (macOS microphone and Screen Recording status; only the mic can be prompted).
- Brain: `POST /memory/items {text, type}` saves the "what you need" answer as
  a `user` memory through the same dedup path as `remember`.

## Verifying it

```bash
npm run test:onboarding                                   # the two pure modules
node scripts/verify-onboarding.js --home /tmp/ob --theme light   # the real app over CDP
node scripts/verify-onboarding.js --home /tmp/ob --theme dark
```

The harness launches `electron .` on an isolated profile, stands in for the
server (a canned catalogue with real Composio logos, a fake sign-in link, a
connection that lands after two polls, scripted permissions), walks every step
through the real renderer, and writes screenshots plus
`docs/verify-onboarding-<tag>.json`. Representative screenshots live in
`docs/screenshots/ob-*.png`.
