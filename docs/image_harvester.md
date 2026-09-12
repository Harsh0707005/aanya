# Image harvester (`orchestrator/image_harvest/`, tool `image_harvester`)

HTTP-first image discovery for aanya. Given one or more page URLs (or a site
to crawl), it finds every image a page actually references, downloads the
bytes, deduplicates them by **sha256**, stores the bytes content-addressed
in S3 (or a local filesystem backend for offline use), and writes rich
*textual* metadata to a dedicated Postgres schema `image_harvest`.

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

## Actions

| action | purpose |
|---|---|
| `harvest_urls` | Fetch specific page URL(s), extract + store images |
| `harvest_site` | Crawl from a seed (`scope`: host / subdomains / path / list) |
| `run_status` / `list_runs` | Progress and history |
| `resume_run` / `cancel_run` | Lease-based resumability; cooperative cancel |
| `list_images` / `get_image` | Browse corpus; `get_image` includes a 15-minute presigned URL |
| `search_metadata` | Postgres full-text over alt/title/caption/nearby/filename (no embeddings) |
| `stats` / `dedupe_report` | Counts, mime/kind breakdown, exact-dup rate |
| `export_manifest` | jsonl/csv dump of a run's occurrences |

Returns prose with numbers, e.g.
`Harvested 42 pages (3 errors), found 611 image references, stored 380 new
(231 exact duplicates), 74 MB. Run #17 — full report: ~/Documents/ImageHarvester/run-17.md`.

## Env vars (names only)

See `.env.example` for the full commented list. The important ones:

- `IMAGE_HARVEST_S3_BUCKET` / `IMAGE_HARVEST_S3_PREFIX` / `IMAGE_HARVEST_REGION`
- `IMAGE_HARVEST_AWS_ACCOUNT` or `IMAGE_HARVEST_AWS_PROFILE` (reuses
  `aws_integration.resolve_session` — no second credential path)
- `IMAGE_HARVEST_STORE_BACKEND` = `s3` | `local` | `auto`
- Politeness: `IMAGE_HARVEST_HOST_RPS`, `IMAGE_HARVEST_*_CONCURRENCY`,
  `IMAGE_HARVEST_MAX_*`, `IMAGE_HARVEST_UA_CONTACT`
- Optional text summary: `IMAGE_HARVEST_SUMMARY_ENABLED` (default false),
  `IMAGE_HARVEST_SUMMARY_MAX_CALLS`
- Reports: `IMAGE_HARVEST_OUT_DIR` (default `~/Documents/ImageHarvester`)
- Reuses existing `DATABASE_URL`

## Politeness

Contactable User-Agent, robots.txt cached 24h per host (404 = allow, 5xx =
disallow and record `status=disallowed`), Crawl-delay honoured, per-host
token bucket (default 1 req/s, burst 2), per-host concurrency 1, streamed
byte caps, exponential backoff + `Retry-After` on 429/503, real page URL
sent as `Referer`. Never hammers a host.

## No vision model ever sees the pixels

The optional LLM pass compresses **text** signals only (alt, title,
aria-label, figcaption, nearby text, page title/URL). Image bytes never
leave the machine for a model. Vision annotation is a later phase and is
out of scope here.

## Copyright / provenance

Harvesting copies images. Every occurrence keeps `page_url`, `image_url`,
and `captured_at` so attribution and takedown stay answerable. Use against
sites you have a right to mirror; robots and rate limits are the minimum
bar, not a licence.

## CLI

```bash
.venv/bin/aanya-harvest harvest-urls https://example.com
.venv/bin/aanya-harvest harvest-site https://example.com --scope host --max-pages 50
.venv/bin/aanya-harvest resume-run 17
.venv/bin/aanya-harvest run-status 17
.venv/bin/aanya-harvest stats --run-id 17
# equivalent:
python -m orchestrator.image_harvest.cli harvest-urls https://example.com
```

## Deferred to later phases

- **Phase 2** — automated browser-render escalation (`render=true` is
  recognised in Phase 1 but returns an informative "not yet available"
  string; the shared extraction JS constant is already in `extract.py`).
- **Phase 3** — near-duplicate *linking* via dHash (`similar` table exists
  but is unused); S3 lifecycle / prune.
- **Phase 5** — vision annotations over pixels (explicitly out of scope).
