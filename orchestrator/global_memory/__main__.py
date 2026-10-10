"""python -m orchestrator.global_memory sync|stats|search "<query>"|core

  sync    load seed.json into the table (upsert, deactivate removed, embed)
  stats   counts of active items by kind
  search  the items closest to a query (what aanya would retrieve)
  core    the always-on rules block as aanya sees it (all tools available)
"""
from __future__ import annotations

import json
import sys

from dotenv import load_dotenv


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print(__doc__)
        return 2
    from . import core_block, search, stats, sync_from_seed

    cmd = args[0]
    if cmd == "sync":
        print(json.dumps(sync_from_seed()))
    elif cmd == "stats":
        print(json.dumps(stats()))
    elif cmd == "search" and len(args) > 1:
        for h in search(" ".join(args[1:])):
            print(f"{h['score']:.3f}  [{h['kind']}] {h['text'][:200]}")
    elif cmd == "core":
        import os

        os.environ.setdefault("AANYA_GLOBAL_MEMORY", "1")
        print(core_block())
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
