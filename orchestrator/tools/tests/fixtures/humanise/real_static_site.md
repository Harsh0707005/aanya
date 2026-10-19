It's a **hand-built, zero-framework static site** — deliberately no React, no build step, no dependencies.

Concretely:
- **HTML** — one `index.html`, semantic markup, accessible (skip links, ARIA labels)
- **CSS** — a single hand-written `css/site.css` with custom properties (CSS variables) driving the dual theme — warm near-black dark mode + a light mode, switchable via a toggle and respecting OS preference
- **JavaScript** — two tiny vanilla files: `theme.js` (theme switching, runs inline early to avoid flash) and `site.js` (scroll-reveal, mobile nav) — no frameworks, no libraries
- **Assets** — self-made SVG/PNG favicons, apple-touch-icon, and a 1200×630 OG image for link previews

No cookies, no trackers, no external fonts or CDNs — everything's local, so it loads fast and can be hosted on any static host (Vercel, Netlify, GitHub Pages, S3) or even served off the same server as the PWA.

The thinking behind that choice: for a single marketing page whose whole point is *speed and elegance*, a build chain and a JS framework would've been pure overhead — plain HTML/CSS keeps it quick, cheap to host, and essentially unbreakable. The heavy lifting (Claude Code in Fable mode) went into the copy, structure, and design, not the plumbing.
