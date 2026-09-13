# Image harvester (`orchestrator/image_harvest/`, tool `image_harvester`)

HTTP-first image discovery for aanya. Given one or more page URLs (or a site
to crawl), or **name/category seeds** (Wikipedia + Wikimedia Commons), it
finds every image a page actually references, **skips web furniture**
(favicons, logos, sprites, placeholders, tiny pixels) at extract + decode
time, downloads the bytes, deduplicates them by **sha256**, stores the bytes
content-addressed in S3 (or a local filesystem backend), writes rich
*textual* metadata to a dedicated Postgres schema `image_harvest`, and runs
**local OpenCV focus analysis** (default focus=`human` — faces/people).

Image pixels are **never** sent to an external vision/AI API. The optional
text-only LLM summary pass (``IMAGE_HARVEST_SUMMARY_ENABLED``) compresses
alt/caption/nearby text into a short description **and** structured
``person_names`` / ``person_roles`` / ``context`` — still never the image
itself. An offline heuristic always fills those fields even when the LLM
pass is disabled.

## Person names, context, identity, provenance

Every occurrence stores structured, queryable fields (plus the raw text
already FTS-indexed):

| Field | Meaning |
|---|---|
| `person_names` / `person_roles` | Named people + honorifics/roles from surrounding TEXT |
| `context` | What they are doing / why they appear |
| `page_title`, `site_name`, `section`, `page_topic` | Source identity |
| `seed`, `seed_category`, `discovery_source` | Which discovery seed led here (NULL for link-followed pages) |
| `license`, `attribution`, `creator`, `credit` | Commons/Wikipedia extmetadata when available |
| `names_source` | `heuristic` \| `llm` \| `merged` |

`images.person_names` is a roll-up across occurrences; `has_named_person`
flags images that have at least one name. Search filters:
`person_name`, `has_named_person`, `seed`, `seed_category`,
`discovery_source`, `page_topic`. FTS also covers `person_names` + `context`.

Face/people detection stays **local OpenCV only** — no face recognition or
vision API identifies who is in the photo.

## Two-store split

| Store | Holds | Identity |
|---|---|---|
| S3 (or local) | Immutable image bytes | content-addressed key `images/<h2>/<h2>/<sha256>.<ext>` |
| Postgres `image_harvest` | Runs, frontier, pages, visits, images, occurrences | sha256 for images; occurrence rows for every place an image was seen |

One image on forty pages ⇒ **1** `images` row + **40** `occurrences` rows.
A duplicate download never re-uploads bytes (`head_object` / DB lookup
short-circuits); it only adds another occurrence.

**dHash** (64-bit perceptual hash) is computed and stored at ingest for a
later near-dup *linking* phase. Phase 1 deliberately never merges or
dedupes on dHash — sha256 is the only identity.

## Furniture filter

Before download (metadata) and again after decode (real dimensions),
candidates matching favicon/`apple-touch-icon` kinds, logo/sprite/placeholder
filename signals, tracking pixels, or below-min dimensions are dropped and
counted in run stats (`dropped` / `dropped_total`). People-safe tokens
(avatar, headshot, portrait, staff, …) are preserved. Tunable via
`IMAGE_HARVEST_FILTER_FURNITURE`, `IMAGE_HARVEST_EXCLUDE_KINDS`,
`IMAGE_HARVEST_MIN_DIM`, `IMAGE_HARVEST_MIN_AREA`,
`IMAGE_HARVEST_EXCLUDE_FILENAME_PATTERN`.

## Focus / human analysis

`IMAGE_HARVEST_FOCUS` (default `human`) selects a registered category.
`human` runs OpenCV Haar cascades locally (frontal/profile/eye/fullbody when
available) plus a soft text boost from alt/title/caption — text alone never
sets `is_human=true`. Other categories (`furniture`, `aesthetics`, `logos`)
are scaffolded (keyword-only) so they can be filled later. Non-focus images
are still harvested; they just score lower.

New nullable columns on `image_harvest.images`: `analyzed_at`, `focus`,
`focus_score`, `focus_hit`, `face_count`, `face_boxes`, `largest_face_ratio`,
`is_human`, `people_score`, `detector`, `visual_error`. Idempotent migration
runs on every schema ensure.

## Actions

| action | purpose |
|---|---|
| `harvest_urls` | Fetch specific page URL(s), extract + store images |
| `harvest_site` | Crawl from a seed (`scope`: host / subdomains / path / list / open) |
| `harvest_discover` | Expand names/categories via Wikipedia + Commons into the frontier |
| `analyze_images` | Backfill local focus analysis (`run_id`, `limit`, `focus`, `only_unanalyzed`) |
| `run_status` / `list_runs` | Progress and history |
| `resume_run` / `cancel_run` | Lease-based resumability; cooperative cancel |

**The URL frontier is a single shared pool, not one per run.** `urls.run_id`
is provenance (which run first discovered/enqueued a URL) — `claim_url` and
the crawl loop's liveness checks (`frontier_counts`, `reclaim_stale_leases`)
operate globally across every run, so a run that ends (page-cap reached, a
new name-loop cycle starts, a restart) never strands its still-pending
backlog under an old/finished `run_id`. Fixed 2026-09-13 after a live
incident: the frontier held 8,942 already-discovered, permanently
unreachable pending URLs under older run_ids while the "current" run's own
(run-scoped) frontier read as empty and the crawler sat idle. See
`orchestrator/image_harvest/store.py`'s `claim_url` docstring for the full
story. `store.adopt_orphaned_urls(target_run_id)` is an optional admin
helper (not used by the crawler itself) for reassigning provenance — e.g.
for per-run reporting — without hitting `urls_run_id_url_key`.
| `list_images` / `get_image` | Browse corpus; filters: `is_human`, `focus`, `min_people_score`, `min_face_count`, `has_faces`, `person_name`, `has_named_person`, `seed`, `seed_category`, `discovery_source`, `page_topic` |
| `search_metadata` | Postgres FTS (+ names/context) and the same filters; `person_name` / `seed` work without a free-text `query` |
| `stats` / `dedupe_report` | Counts, human/face breakdown, top person names, named-person share, people_score buckets, top hosts, mime/kind |
| `export_manifest` | jsonl/csv dump of a run's occurrences (includes names/context/seed/license) |

## Env vars (names only)

See `.env.example` for the full commented list. Important ones:

- `IMAGE_HARVEST_S3_BUCKET` / `IMAGE_HARVEST_S3_PREFIX` / `IMAGE_HARVEST_REGION`
- `IMAGE_HARVEST_AWS_ACCOUNT` or `IMAGE_HARVEST_AWS_PROFILE`
- `IMAGE_HARVEST_FOCUS=human`, furniture filter knobs, discovery RPS/max pages
- Politeness: `IMAGE_HARVEST_HOST_RPS`, concurrency, timeouts, `IMAGE_HARVEST_UA_CONTACT`
- Optional text summary: `IMAGE_HARVEST_SUMMARY_ENABLED` (default false) —
  text-only structured JSON (`description`, `person_names`, `person_roles`,
  `context`) merged with the offline heuristic; never sends pixels
- Reuses existing `DATABASE_URL` (writes **only** the `image_harvest` schema)

## Politeness

Contactable User-Agent, robots.txt cached 24h per host, Crawl-delay
honoured, per-host token bucket (default 1 req/s), discovery also capped at
1 req/s against Wikimedia APIs. No personal social-media scrapes — public
Wikipedia/Commons (and open web pages you seed) only.

## CLI

```bash
.venv/bin/aanya-harvest harvest-urls https://example.com
.venv/bin/aanya-harvest harvest-site https://example.com --scope host --max-pages 50
.venv/bin/aanya-harvest harvest-discover --focus human --names "Mary Kom,A. R. Rahman" \
    --categories "Category:People of India" --max-pages 80 --max-depth 1
.venv/bin/aanya-harvest analyze-images --limit 200 --focus human
.venv/bin/aanya-harvest resume-run 17
.venv/bin/aanya-harvest run-status 17
.venv/bin/aanya-harvest stats --run-id 17
```

## Deferred

- **Phase 2** — automated browser-render escalation
- **Phase 3** — near-duplicate *linking* via dHash
- Remote vision APIs — explicitly out of scope (local Haar only)
