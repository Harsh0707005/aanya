Love this one — and good news: a lot of the machinery already exists, so this is very buildable. Here's how I'd architect it.

Entity research, to me, is a pipeline with four passes:

1. **Discovery** — take the name plus context, expand it into a batch of smart queries across engines, aimed at bio pages, news, mentions.
2. **Profile harvest** — a dedicated pass that hunts every account: LinkedIn, X, GitHub, Instagram, Reddit, Quora, YouTube, and builds a link list with confidence on each.
3. **Deep web** — domain-specific digs based on entity type. For a person: professional licenses, academic records, patents, court and press. For an org: registries, funding data, reviews, job posts, suppliers.
4. **Verify + assemble** — cross-check facts across sources, mark confidence, and deliver a structured dossier with source links, saved as a file or pushed to your HUD.

Underneath, we'd chain what already exists: web_search for the query pass, the automation Chrome for sites that block scrapers, and Google Lens in the browser for the photo case. What we build new is one orchestrator tool that plans the campaign, tracks what it's found, dedupes, and writes the dossier.

Honest constraints: LinkedIn blocks anonymous scraping hard, so that pass runs through the browser signed in, which raises an identity question. Some deep data sits behind paywalls or data-broker sites, which I'd exclude by default. And identifying a stranger purely from a photo would mean face-match services like PimEyes, which I won't touch unless you explicitly push for it — Lens can still find matching images of someone we already know.

Three questions that shape the build: first, who are the typical subjects — people and orgs in your business life, and do you usually need a fast skim or a full deep dossier? Second, the photo case — is it identifying who someone is from a photo, or enriching context on a known person? Third, for gated sites like LinkedIn — fine with her using her own persona accounts, or should it use yours?
