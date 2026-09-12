"""Per-run report: short prose string + full markdown file on disk."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path


def out_dir() -> Path:
    raw = os.environ.get("IMAGE_HARVEST_OUT_DIR") or "~/Documents/ImageHarvester"
    path = Path(os.path.expanduser(raw))
    path.mkdir(parents=True, exist_ok=True)
    return path


def format_bytes(n: int) -> str:
    n = int(n or 0)
    if n < 1024:
        return f"{n} B"
    if n < 1024**2:
        return f"{n / 1024:.1f} KB"
    if n < 1024**3:
        return f"{n / 1024**2:.1f} MB"
    return f"{n / 1024**3:.2f} GB"


def short_summary(stats: dict, run_id: int, report_path: str | None = None) -> str:
    pages_ok = int(stats.get("pages_ok", 0))
    pages_err = int(stats.get("pages_error", 0))
    refs = int(stats.get("candidates", 0))
    kept = int(stats.get("candidates_kept", refs))
    stored = int(stats.get("images_stored", 0))
    deduped = int(stats.get("images_deduped", 0))
    nbytes = int(stats.get("bytes_in", 0))
    disallowed = int(stats.get("pages_disallowed", 0))
    dropped = int(stats.get("dropped_total", 0))
    drop_bits = stats.get("dropped") or {}
    drop_detail = ""
    if isinstance(drop_bits, dict) and drop_bits:
        drop_detail = " (" + ", ".join(f"{k}={v}" for k, v in sorted(drop_bits.items())) + ")"
    parts = [
        f"Harvested {pages_ok} pages"
        + (f" ({pages_err} errors)" if pages_err else ""),
    ]
    if disallowed:
        parts[0] += f", {disallowed} disallowed by robots"
    if dropped:
        parts.append(
            f"found {refs} image references (kept {kept}, dropped {dropped}{drop_detail})"
        )
    else:
        parts.append(f"found {refs} image references")
    parts.append(
        f"stored {stored} new"
        + (f" ({deduped} exact duplicates)" if deduped else "")
    )
    parts.append(format_bytes(nbytes))
    line = ", ".join(parts) + f". Run #{run_id}"
    if report_path:
        line += f" — full report: {report_path}"
    return line


def write_report(run_id: int, stats: dict, *, label: str | None = None) -> Path:
    path = out_dir() / f"run-{run_id}.md"
    lines = [
        f"# Image harvest run #{run_id}",
        "",
        f"- label: {label or '(none)'}",
        f"- finished: {datetime.now().isoformat(timespec='seconds')}",
        f"- status: {stats.get('status', 'completed')}",
        "",
        "## Counts",
        "",
        f"- pages ok: {stats.get('pages_ok', 0)}",
        f"- pages error: {stats.get('pages_error', 0)}",
        f"- pages disallowed: {stats.get('pages_disallowed', 0)}",
        f"- pages skipped unchanged: {stats.get('pages_skipped', 0)}",
        f"- distinct hosts fetched: {stats.get('distinct_hosts', 0)}",
        f"- hosts discovered (enqueued): {stats.get('hosts_discovered', 0)}",
        f"- image references (candidates): {stats.get('candidates', 0)}",
        f"- candidates kept after furniture filter: {stats.get('candidates_kept', stats.get('candidates', 0))}",
        f"- dropped (furniture/tiny): {stats.get('dropped_total', 0)}",
        f"- images stored (new): {stats.get('images_stored', 0)}",
        f"- exact duplicates (occurrence only): {stats.get('images_deduped', 0)}",
        f"- bytes downloaded: {format_bytes(int(stats.get('bytes_in', 0)))}",
        "",
    ]
    dropped = stats.get("dropped") or {}
    if isinstance(dropped, dict) and dropped:
        lines.append("## Dropped by reason")
        lines.append("")
        for reason, n in sorted(dropped.items()):
            lines.append(f"- {reason}: {n}")
        lines.append("")
    errors = stats.get("errors") or []
    if errors:
        lines.append("## Errors")
        lines.append("")
        for e in errors[:50]:
            lines.append(f"- {e}")
        lines.append("")
    summary = stats.get("summary_pass")
    if summary:
        lines.append("## Text summary pass")
        lines.append("")
        lines.append(f"- {summary}")
        lines.append("")
    lines.append(
        "_No vision model was sent any image pixels. The optional summary "
        "pass compresses textual metadata only._"
    )
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
