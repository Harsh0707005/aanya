"""Backfill local focus analysis over already-stored images.

Pulls bytes from S3/local storage for rows with ``analyzed_at IS NULL``
(or all rows when ``only_unanalyzed=False``), runs ``focus.analyze_image``,
and UPDATEs the image row. Resumable and safe alongside a live crawler —
each UPDATE is its own short transaction.
"""

from __future__ import annotations

from typing import Optional

from . import focus, sink, store


def analyze_images(
    *,
    run_id: int | None = None,
    limit: int = 100,
    focus_name: str | None = None,
    only_unanalyzed: bool = True,
    storage: sink.Storage | None = None,
) -> str:
    """Backfill focus analysis. Returns a human-readable summary string."""
    try:
        storage = storage or sink.resolve_backend()
    except ValueError as exc:
        return f"error: {exc}"

    rows = store.list_unanalyzed_images(
        run_id=run_id,
        limit=max(1, int(limit or 100)),
        only_unanalyzed=bool(only_unanalyzed),
    )
    if not rows:
        return (
            "No images to analyze"
            + (" (all already analyzed)" if only_unanalyzed else "")
            + "."
        )

    ok = 0
    human = 0
    missing = 0
    errors = 0
    store_failed = 0
    for row in rows:
        key = row.get("s3_key") or ""
        sha = row.get("sha256") or ""
        try:
            data = storage.get(key)
        except Exception:
            data = None
        if not data:
            missing += 1
            wrote = store.update_image_analysis(
                sha,
                focus=focus_name or focus.current_focus(),
                focus_score=0.0,
                focus_hit=False,
                face_count=0,
                face_boxes=[],
                largest_face_ratio=0.0,
                is_human=False,
                people_score=0.0,
                detector="missing_bytes",
                visual_error="object bytes not found in storage",
            )
            if not wrote:
                store_failed += 1
                errors += 1
            continue
        meta = store.occurrence_text_for_image(sha)
        try:
            result = focus.analyze_image(data, focus=focus_name, meta=meta)
            wrote = store.update_image_analysis(sha, **result.as_store_kwargs())
            if not wrote:
                # UPDATE failed — analyzed_at stays NULL for the next backfill.
                store_failed += 1
                errors += 1
                continue
            ok += 1
            if result.is_human or result.focus_hit:
                human += 1
        except Exception as exc:
            errors += 1
            wrote = store.update_image_analysis(
                sha,
                focus=focus_name or focus.current_focus(),
                focus_score=0.0,
                focus_hit=False,
                face_count=0,
                face_boxes=[],
                largest_face_ratio=0.0,
                is_human=False,
                people_score=0.0,
                detector="error",
                visual_error=str(exc)[:200],
            )
            if not wrote:
                store_failed += 1

    parts = [
        f"Analyzed {ok}/{len(rows)} image(s)",
        f"focus={focus_name or focus.current_focus()}",
        f"human/focus hits={human}",
    ]
    if missing:
        parts.append(f"missing bytes={missing}")
    if errors:
        parts.append(f"errors={errors}")
    if store_failed:
        parts.append(
            f"store_failed={store_failed} (left unanalyzed for next only_unanalyzed run)"
        )
    if run_id is not None:
        parts.append(f"run=#{run_id}")
    return "; ".join(parts) + "."
