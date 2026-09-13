"""CLI for headless image harvest runs.

    python -m orchestrator.image_harvest.cli harvest-urls https://example.com
    python -m orchestrator.image_harvest.cli harvest-site https://example.com --scope host
    python -m orchestrator.image_harvest.cli harvest-open https://a.com https://b.com
    python -m orchestrator.image_harvest.cli harvest-discover --focus human --names "Mary Kom"
    python -m orchestrator.image_harvest.cli analyze-images --limit 100
    python -m orchestrator.image_harvest.cli resume-run 17
    python -m orchestrator.image_harvest.cli run-status 17
    python -m orchestrator.image_harvest.cli stats
    python -m orchestrator.image_harvest.cli name-loop --cycles 1
    python -m orchestrator.image_harvest.cli name-loop-status
    python -m orchestrator.image_harvest.cli name-loop-report
    python -m orchestrator.image_harvest.cli name-loop-seed --count 20 --offline
    python -m orchestrator.image_harvest.cli name-loop-stop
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

    p_disc = sub.add_parser(
        "harvest-discover",
        help="Name/category-seeded discovery via Wikipedia + Wikimedia Commons",
    )
    p_disc.add_argument("--names", default="", help="Comma/newline-separated person/topic names")
    p_disc.add_argument(
        "--categories",
        default="",
        help="Comma/newline-separated Commons categories (Category:…)",
    )
    p_disc.add_argument("--names-file", default=None)
    p_disc.add_argument("--focus", default="human")
    p_disc.add_argument("--max-pages", type=int, default=None)
    p_disc.add_argument("--max-depth", type=int, default=1)
    p_disc.add_argument("--label", default=None)
    p_disc.add_argument("--run-id", type=int, default=None)
    p_disc.add_argument(
        "--use-defaults",
        action="store_true",
        help="Include built-in Indian/global people name+category seeds",
    )
    p_disc.add_argument(
        "--enqueue-only",
        action="store_true",
        help="Enqueue into the frontier but do not run yet",
    )

    p_an = sub.add_parser(
        "analyze-images",
        help="Backfill local OpenCV focus analysis over stored images",
    )
    p_an.add_argument("--run-id", type=int, default=None)
    p_an.add_argument("--limit", type=int, default=100)
    p_an.add_argument("--focus", default=None)
    p_an.add_argument(
        "--all",
        action="store_true",
        help="Re-analyze even rows that already have analyzed_at set",
    )

    p_resume = sub.add_parser("resume-run", help="Resume a paused/interrupted run")
    p_resume.add_argument("run_id", type=int)

    p_status = sub.add_parser("run-status", help="Show run progress")
    p_status.add_argument("run_id", type=int)

    p_stats = sub.add_parser("stats", help="Corpus / run stats")
    p_stats.add_argument("--run-id", type=int, default=None)
    p_stats.add_argument("--host", default=None)

    p_loop = sub.add_parser(
        "name-loop",
        help="Self-expanding Indian-name → image discovery loop",
    )
    p_loop.add_argument("--cycles", type=int, default=None)
    p_loop.add_argument("--names-per-cycle", type=int, default=None)
    p_loop.add_argument("--max-pages", type=int, default=None)
    p_loop.add_argument("--sleep", type=float, default=None)
    p_loop.add_argument("--sources", default="", help="Comma-separated discovery sources")
    p_loop.add_argument("--label", default="name-loop")
    p_loop.add_argument("--offline-names", action="store_true")
    p_loop.add_argument("--no-feedback", action="store_true")
    p_loop.add_argument("--stop-file", default=None)
    p_loop.add_argument("--wikidata-offset", type=int, default=None)

    sub.add_parser("name-loop-status", help="Loop state + queue + corpus at a glance")

    p_report = sub.add_parser(
        "name-loop-report",
        help="Before/after yield report for the name loop",
    )
    p_report.add_argument("--since", default="", help="ISO timestamp pivot (default: first cycle)")

    p_seed = sub.add_parser(
        "name-loop-seed",
        help="Inject names into the seed queue without running",
    )
    p_seed.add_argument("--names", default="", help="Comma-separated names")
    p_seed.add_argument("--count", type=int, default=None)
    p_seed.add_argument("--offline", action="store_true")
    p_seed.add_argument("--gender", default="")
    p_seed.add_argument("--region", default="")

    sub.add_parser(
        "name-loop-stop",
        help="Write the stop file so a running name-loop exits cleanly",
    )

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
    elif args.cmd == "harvest-discover":
        out = _image_harvester(
            action="harvest_discover",
            names=args.names,
            categories=args.categories,
            names_file=args.names_file or "",
            focus=args.focus or "human",
            max_pages=args.max_pages,
            max_depth=args.max_depth,
            label=args.label or "",
            run_id=args.run_id,
            use_defaults=bool(args.use_defaults),
            background=bool(args.enqueue_only),
        )
    elif args.cmd == "analyze-images":
        out = _image_harvester(
            action="analyze_images",
            run_id=args.run_id,
            limit=args.limit,
            focus=args.focus or "",
            only_unanalyzed=not bool(args.all),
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
    elif args.cmd == "name-loop":
        out = _image_harvester(
            action="name_loop",
            cycles=args.cycles,
            names_per_cycle=args.names_per_cycle,
            max_pages=args.max_pages,
            sleep_seconds=args.sleep,
            sources=args.sources or "",
            label=args.label or "name-loop",
            offline_names=bool(args.offline_names),
            feedback=not bool(args.no_feedback),
            stop_file=args.stop_file or "",
            wikidata_offset=args.wikidata_offset,
        )
    elif args.cmd == "name-loop-status":
        out = _image_harvester(action="name_loop_status")
    elif args.cmd == "name-loop-report":
        out = _image_harvester(action="name_loop_report", since=args.since or "")
    elif args.cmd == "name-loop-seed":
        out = _image_harvester(
            action="name_seed_add",
            names=args.names or "",
            count=args.count,
            offline_names=bool(args.offline),
            gender=args.gender or "",
            region=args.region or "",
        )
    elif args.cmd == "name-loop-stop":
        from orchestrator.image_harvest import loop as name_loop

        out = name_loop.write_stop_file()
    else:
        parser.error(f"unknown command {args.cmd}")
        return 2

    print(out)
    return 1 if out.startswith("error:") else 0


if __name__ == "__main__":
    sys.exit(main())
