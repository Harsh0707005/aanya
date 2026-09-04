# aanya — launch site

A single-page Next.js (App Router) site for **aanya**, Harsh's personal AI assistant and orchestrator.
Fully statically exported — no server runtime needed at deploy time. No trackers, no cookies, no third-party requests.

## Layout

```
app/
  layout.tsx       root layout, metadata, pre-paint theme script
  page.tsx         the page (all copy)
  globals.css      all styles (dark by default, light via OS preference or the toggle)
components/
  SiteEnhancements.tsx   scroll reveal, mobile nav, colour-scheme toggle
public/            favicon (SVG + PNG), Apple touch icon, Open Graph image
out/               static export from `npm run build` (deploy this)
```

## Develop locally

```
npm install
npm run dev
```

Then open <http://localhost:3000/>.

## Build & preview

```
npm run build
```

That writes a plain static site into `out/`. Preview it with any static file server:

```
cd out
python3 -m http.server 8377
```

Then open <http://localhost:8377/>.

## Deploy

Deploy the contents of `out/` to any static host.

- **Vercel / Netlify**: connect the repo (build command `npm run build`, output directory `out`), or upload `out/` directly.
- **GitHub Pages**: publish the `out/` directory (or sync it to the Pages branch).
- **S3 + CloudFront**: `aws s3 sync out/ s3://<bucket> --delete`, set `index.html` as the index document, then put CloudFront in front for HTTPS and caching.

## Domain / Open Graph URL

Open Graph and Twitter image tags are built from `metadataBase` plus `/og.png`.
Until the site has a real domain, `SITE_URL` in `app/layout.tsx` is a placeholder (`https://aanya.example.com`).
**TODO: replace `SITE_URL` / `metadataBase` with the real domain when the site gets one** — that constant at the top of `app/layout.tsx` is the single place to change.

## Editing

- Copy lives in `app/page.tsx` only.
- Colours and type scale are CSS custom properties at the top of `app/globals.css`.
- The accent is one warm amber; keep it that way.
