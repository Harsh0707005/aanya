"""CLI for headless image harvest runs.

    python -m orchestrator.image_harvest.cli harvest-urls https://example.com
    python -m orchestrator.image_harvest.cli harvest-site https://example.com --scope host
    python -m orchestrator.image_harvest.cli harvest-open https://a.com https://b.com
    python -m orchestrator.image_harvest.cli resume-run 17
    python -m orchestrator.image_harvest.cli run-status 17
    python -m orchestrator.image_harvest.cli stats
"""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aanya-harvest", description="aanya image harvester")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_urls = sub.add_parser("harvest-urls", help="Harvest specific page URL(s)")
    p_urls.add_argument("urls", nargs="+")
    p_urls.add_argument("--label", default=None)
    p_urls.add_argument("--force", action="store_true")

    p_site = sub.add_parser("harvest-site", help="Crawl a site")
    p_site.add_argument("site")
    p_site.add_argument(
        "--scope",
        default="host",
        choices=["host", "subdomains", "path", "list", "open", "web"],
    )
    p_site.add_argument("--max-pages", type=int, default=None)
    p_site.add_argument("--max-depth", type=int, default=None)
    p_site.add_argument("--include-pattern", default=None)
    p_site.add_argument("--exclude-pattern", default=None)
    p_site.add_argument("--follow-sitemap", action="store_true")
    p_site.add_argument("--label", default=None)

    p_open = sub.add_parser(
        "harvest-open",
        help="Cross-host open-web crawl from one or more seed URLs",
    )
    p_open.add_argument("seeds", nargs="+")
    p_open.add_argument("--max-pages", type=int, default=None)
    p_open.add_argument("--max-depth", type=int, default=None)
    p_open.add_argument("--label", default=None)
    p_open.add_argument("--include-pattern", default=None)
    p_open.add_argument("--exclude-pattern", default=None)
    p_open.add_argument("--follow-sitemap", action="store_true")

    p_resume = sub.add_parser("resume-run", help="Resume a paused/interrupted run")
    p_resume.add_argument("run_id", type=int)

    p_status = sub.add_parser("run-status", help="Show run progress")
    p_status.add_argument("run_id", type=int)

    p_stats = sub.add_parser("stats", help="Corpus / run stats")
    p_stats.add_argument("--run-id", type=int, default=None)
    p_stats.add_argument("--host", default=None)

    args = parser.parse_args(argv)

    # Dispatch through the tool handler so CLI and agent paths stay identical.
    from orchestrator.tools.image_harvester import _image_harvester

    if args.cmd == "harvest-urls":
        out = _image_harvester(
            action="harvest_urls",
            urls=args.urls,
            label=args.label or "",
            force=bool(args.force),
        )
    elif args.cmd == "harvest-site":
        out = _image_harvester(
            action="harvest_site",
            site=args.site,
            scope=args.scope,
            max_pages=args.max_pages,
            max_depth=args.max_depth,
            include_pattern=args.include_pattern or "",
            exclude_pattern=args.exclude_pattern or "",
            follow_sitemap=bool(args.follow_sitemap),
            label=args.label or "",
        )
    elif args.cmd == "harvest-open":
        out = _image_harvester(
            action="harvest_site",
            site=args.seeds[0],
            urls=args.seeds,
            scope="open",
            max_pages=args.max_pages,
            max_depth=args.max_depth,
            include_pattern=args.include_pattern or "",
            exclude_pattern=args.exclude_pattern or "",
            follow_sitemap=bool(args.follow_sitemap),
            label=args.label or "",
        )
    elif args.cmd == "resume-run":
        out = _image_harvester(action="resume_run", run_id=args.run_id)
    elif args.cmd == "run-status":
        out = _image_harvester(action="run_status", run_id=args.run_id)
    elif args.cmd == "stats":
        out = _image_harvester(
            action="stats",
            run_id=args.run_id,
            host=args.host or "",
        )
    else:
        parser.error(f"unknown command {args.cmd}")
        return 2

    print(out)
    return 1 if out.startswith("error:") else 0


if __name__ == "__main__":
    sys.exit(main())
