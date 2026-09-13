"""Hermetic tests for image_harvest.loop (no network, no real DB)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestrator.image_harvest import loop, namegen, sources
from orchestrator.image_harvest.namegen import NameSeed
from orchestrator.image_harvest.sources import SourceHit
from orchestrator.tools.image_harvester import _ACTIONS, _image_harvester


# ── fakes ────────────────────────────────────────────────────────────


class FakeStore:
    """In-memory stand-in for the store helpers the loop touches."""

    def __init__(self):
        self.name_seeds: list[dict] = []
        self._next_id = 1
        self.loop_state: dict = {}
        self.runs: dict[int, dict] = {}
        self._next_run = 100
        self.enqueued: list[dict] = []
        self.finished_seeds: list[dict] = []
        self.person_names_by_run: dict[int, list[str]] = {}
        self._frontier_counts: dict[int, dict] = {}
        self.category_seeds: list[dict] = []
        self._next_cat_id = 1
        self.finished_category_seeds: list[dict] = []
        self.corpus = {
            "images": 10,
            "is_human": 4,
            "human_named": 2,
            "human_face_named": 1,
            "occurrences": 12,
            "pages": 5,
            "hosts": 3,
            "by_discovery_source": {"commons_depicts": 3},
            "top_seeds": [{"seed": "Ada Lovelace", "count": 5}],
            "top_discovery_sources": [{"discovery_source": "commons_depicts", "count": 5}],
            "hours": 2.0,
            "human_per_hour": 2.0,
        }
        self._corpus_calls = 0

    def add_name_seeds(self, rows):
        inserted = dup = skipped = 0
        keys = {r["name_key"] for r in self.name_seeds}
        for row in rows:
            name = " ".join(str(row.get("name") or "").split()).strip()
            if not name:
                skipped += 1
                continue
            key = name.casefold()
            if key in keys:
                dup += 1
                continue
            keys.add(key)
            self.name_seeds.append(
                {
                    "id": self._next_id,
                    "name": name,
                    "name_key": key,
                    "gender": row.get("gender"),
                    "region": row.get("region"),
                    "occupation": row.get("occupation"),
                    "source": row.get("source") or "llm",
                    "qid": row.get("qid"),
                    "status": "queued",
                    "priority": int(row.get("priority") or 0),
                    "attempts": 0,
                    "hits": 0,
                    "notes": row.get("notes"),
                }
            )
            self._next_id += 1
            inserted += 1
        return {"inserted": inserted, "dup": dup, "skipped": skipped}

    def claim_name_seeds(self, n, **_kw):
        out = []
        for seed in self.name_seeds:
            if seed["status"] != "queued":
                continue
            seed["status"] = "claimed"
            seed["attempts"] += 1
            out.append(dict(seed))
            if len(out) >= n:
                break
        return out

    def finish_name_seed(self, name_or_id, *, status, hits, notes=None):
        sid = int(name_or_id)
        for seed in self.name_seeds:
            if seed["id"] == sid:
                seed["status"] = status
                seed["hits"] = hits
                if notes:
                    seed["notes"] = notes
                self.finished_seeds.append({"id": sid, "status": status, "hits": hits})
                return True
        return False

    def name_seed_keys(self):
        return {s["name_key"] for s in self.name_seeds}

    def name_seed_stats(self):
        by_status: dict[str, int] = {}
        by_source: dict[str, int] = {}
        for s in self.name_seeds:
            by_status[s["status"]] = by_status.get(s["status"], 0) + 1
            by_source[s["source"]] = by_source.get(s["source"], 0) + 1
        return {
            "by_status": by_status,
            "by_source": by_source,
            "top_regions": [],
            "top_occupations": [],
            "total_hits": sum(s["hits"] for s in self.name_seeds),
            "total": len(self.name_seeds),
        }

    def loop_state_get(self, key):
        return dict(self.loop_state.get(key) or {})

    def loop_state_set(self, key, value, *, merge=True):
        cur = dict(self.loop_state.get(key) or {})
        if merge:
            cur.update(value or {})
            self.loop_state[key] = cur
        else:
            self.loop_state[key] = dict(value or {})
        return True

    def person_names_for_run(self, run_id, *, limit=40):
        return list(self.person_names_by_run.get(int(run_id), []))[:limit]

    def get_run(self, run_id):
        return self.runs.get(int(run_id))

    def set_run_status(self, run_id, status):
        if int(run_id) in self.runs:
            self.runs[int(run_id)]["status"] = status
            return True
        return False

    def enqueue_urls(self, run_id, urls, **kwargs):
        for url, depth in urls:
            self.enqueued.append(
                {
                    "run_id": run_id,
                    "url": url,
                    "depth": depth,
                    **{k: v for k, v in kwargs.items() if v is not None},
                }
            )
        return len(urls)

    def frontier_counts(self, run_id):
        # Default: nothing left pending (budget covered the enqueue).
        return dict(self._frontier_counts.get(int(run_id), {"pending": 0, "fetching": 0}))

    # ── category_seeds (empty/no-op unless a test seeds self.category_seeds) ──

    def category_seed_count(self):
        return len(self.category_seeds)

    def add_category_seeds(self, rows):
        inserted = dup = skipped = 0
        keys = {c["category_key"] for c in self.category_seeds}
        for row in rows:
            category = " ".join(str(row.get("category") or "").split()).strip()
            if not category:
                skipped += 1
                continue
            key = f"{row.get('kind') or 'commons_category'}::{category.casefold()}"
            if key in keys:
                dup += 1
                continue
            keys.add(key)
            self.category_seeds.append(
                {
                    "id": self._next_cat_id,
                    "category": category,
                    "category_key": key,
                    "kind": row.get("kind") or "commons_category",
                    "status": "queued",
                    "priority": int(row.get("priority") or 0),
                    "hits": 0,
                }
            )
            self._next_cat_id += 1
            inserted += 1
        return {"inserted": inserted, "dup": dup, "skipped": skipped}

    def claim_category_seeds(self, n, **_kw):
        out = []
        for seed in self.category_seeds:
            if seed["status"] != "queued":
                continue
            seed["status"] = "claimed"
            out.append(dict(seed))
            if len(out) >= n:
                break
        return out

    def finish_category_seed(self, seed_id, *, hits, notes=None, requeue=True):
        sid = int(seed_id)
        for seed in self.category_seeds:
            if seed["id"] == sid:
                seed["status"] = "queued" if requeue else "used"
                seed["hits"] += hits
                self.finished_category_seeds.append({"id": sid, "hits": hits})
                return True
        return False

    def category_seed_stats(self):
        by_status: dict[str, int] = {}
        for c in self.category_seeds:
            by_status[c["status"]] = by_status.get(c["status"], 0) + 1
        return {
            "by_status": by_status,
            "by_kind": {},
            "total_hits": sum(c["hits"] for c in self.category_seeds),
            "total": len(self.category_seeds),
        }

    def corpus_window_stats(self, *, since=None, until=None):
        self._corpus_calls += 1
        out = dict(self.corpus)
        out["since"] = since
        out["until"] = until
        # Simulate growth after a cycle.
        if self._corpus_calls > 2:
            out["images"] = self.corpus["images"] + 3
            out["is_human"] = self.corpus["is_human"] + 2
        return out


def _patch_store(monkeypatch, fake: FakeStore):
    # Category/institution legs are exercised by their own dedicated tests
    # (which explicitly seed fake.category_seeds / re-enable the flag). Off
    # by default here so every other run_cycle/run_loop test keeps testing
    # exactly what it says it tests, unaffected by the new discovery legs.
    monkeypatch.setenv("IMAGE_HARVEST_CATEGORY_LOOP_ENABLED", "0")
    monkeypatch.setenv("IMAGE_HARVEST_INSTITUTION_LOOP_ENABLED", "0")
    for name in (
        "add_name_seeds",
        "claim_name_seeds",
        "finish_name_seed",
        "name_seed_keys",
        "name_seed_stats",
        "loop_state_get",
        "loop_state_set",
        "person_names_for_run",
        "get_run",
        "set_run_status",
        "enqueue_urls",
        "frontier_counts",
        "corpus_window_stats",
        "category_seed_count",
        "add_category_seeds",
        "claim_category_seeds",
        "finish_category_seed",
        "category_seed_stats",
    ):
        monkeypatch.setattr(loop.store, name, getattr(fake, name))


# ── run_cycle ────────────────────────────────────────────────────────


def test_run_cycle_claims_discovers_enqueues_and_advances_state(monkeypatch):
    fake = FakeStore()
    fake.add_name_seeds(
        [
            {"name": "Mary Kom", "source": "manual", "qid": "Q454"},
            {"name": "Sachin Tendulkar", "source": "manual", "qid": "Q9488"},
        ]
    )
    _patch_store(monkeypatch, fake)

    # Skip refill legs that need LLM / SPARQL.
    monkeypatch.setattr(loop, "_refill_feedback", lambda **kw: {"inserted": 0})
    monkeypatch.setattr(
        loop,
        "_refill_wikidata",
        lambda **kw: {
            "inserted": 0,
            "offset": 10,
            "occupation_index": 1,
            "fetched": 0,
        },
    )
    monkeypatch.setattr(loop, "_refill_variants", lambda **kw: {"inserted": 0})

    def fake_discover(name, **kw):
        return [
            SourceHit(
                url=f"https://upload.wikimedia.org/wikipedia/commons/{name.replace(' ', '_')}.jpg",
                source="commons_depicts",
                seed=name,
                person_name=name,
                license="CC BY-SA 4.0",
                creator="Photographer",
            )
        ]

    monkeypatch.setattr(loop.sources, "discover_name", fake_discover)
    monkeypatch.setattr(loop.sources, "_default_session", lambda *a, **k: MagicMock())

    started = []
    ran = []

    class FakeRunner:
        def __init__(self, **kw):
            pass

        def start_run(self, seeds, **kw):
            rid = fake._next_run
            fake._next_run += 1
            fake.runs[rid] = {"id": rid, "status": "running", "seeds": seeds}
            started.append((seeds, kw))
            return rid, ""

        def run_until_done(self, run_id):
            ran.append(run_id)
            fake.runs[int(run_id)]["status"] = "completed"
            return {"pages_ok": 1, "images_stored": 1}

    monkeypatch.setattr(loop.runner, "HarvestRunner", FakeRunner)
    monkeypatch.setattr(loop.runner, "resume", lambda *a, **k: "resumed")

    out = loop.run_cycle(
        names_per_cycle=2,
        max_pages_per_cycle=50,
        offline_names=True,
        feedback=False,
        skip_resume=True,
        label="test",
    )

    assert out["names_claimed"] == 2
    assert out["urls_enqueued"] == 2
    assert out["run_id"] is not None
    assert ran == [out["run_id"]]
    assert started and started[0][1]["scope"] == "page"
    assert started[0][1]["max_depth_override"] == 0
    # effective_max_pages: 2 names * 25 hits * 1.5 = 75, capped by page_cap=50 → 50
    assert started[0][1]["max_pages_override"] == 50
    assert out["max_pages_used"] == 50
    assert out.get("pending_leftover") == 0

    # Enqueued with seed + discovery_source.
    assert len(fake.enqueued) == 2
    assert all(e.get("discovery_source") == "commons_depicts" for e in fake.enqueued)
    assert {e.get("seed") for e in fake.enqueued} == {"Mary Kom", "Sachin Tendulkar"}

    # Name seeds finished as used.
    assert len(fake.finished_seeds) == 2
    assert all(f["status"] == "used" and f["hits"] == 1 for f in fake.finished_seeds)

    # Loop state advanced.
    state = fake.loop_state_get("name_loop")
    assert state["cycle"] == 1
    assert state["last_run_id"] == out["run_id"]
    assert state["wikidata_offset"] == 10
    assert state["wikidata_occupation_index"] == 1
    assert state["totals"]["names_claimed"] == 2


def test_run_cycle_category_leg_claims_discovers_and_enqueues(monkeypatch):
    """The broad category/place/occupation discovery leg — a genuine second
    driver alongside names, exercised end-to-end through run_cycle with NO
    name seeds queued at all (categories alone must be able to drive a
    cycle)."""
    fake = FakeStore()
    _patch_store(monkeypatch, fake)
    # Re-enable just the category leg (the blanket disable in _patch_store
    # is for the OTHER tests that don't care about it).
    monkeypatch.setenv("IMAGE_HARVEST_CATEGORY_LOOP_ENABLED", "1")
    monkeypatch.setenv("IMAGE_HARVEST_OPEN_SOURCES_PER_CATEGORY", "0")  # isolate to Commons leg
    # Pre-seed a small, deterministic pool (skip the ~190-entry auto-seed).
    fake.add_category_seeds(
        [{"category": "Category:Farmers of India", "kind": "commons_category"}]
    )

    monkeypatch.setattr(loop, "_refill_feedback", lambda **kw: {"inserted": 0})
    monkeypatch.setattr(
        loop,
        "_refill_wikidata",
        lambda **kw: {"inserted": 0, "offset": 0, "occupation_index": 0, "fetched": 0},
    )
    monkeypatch.setattr(loop, "_refill_variants", lambda **kw: {"inserted": 0})
    monkeypatch.setattr(loop.sources, "discover_name", lambda *a, **k: [])
    monkeypatch.setattr(loop.sources, "_default_session", lambda *a, **k: MagicMock())

    def fake_expand_seeds(*, categories, max_pages, max_depth, http_get=None):
        assert categories == ["Category:Farmers of India"]
        assert callable(http_get)  # routed through the session, not a fresh real one
        return loop.discovery.DiscoveryResult(
            hits=[
                loop.discovery.DiscoveryHit(
                    url="https://upload.wikimedia.org/wikipedia/commons/farmer1.jpg",
                    seed="Category:Farmers of India",
                    source="commons_category",
                    kind="file",
                    title="Farmer1.jpg",
                )
            ]
        )

    monkeypatch.setattr(loop.discovery, "expand_seeds", fake_expand_seeds)

    started = []
    ran = []

    class FakeRunner:
        def __init__(self, **kw):
            pass

        def start_run(self, seeds, **kw):
            rid = fake._next_run
            fake._next_run += 1
            fake.runs[rid] = {"id": rid, "status": "running"}
            started.append((seeds, kw))
            return rid, ""

        def run_until_done(self, run_id):
            ran.append(run_id)
            fake.runs[int(run_id)]["status"] = "completed"
            return {"pages_ok": 1, "images_stored": 1}

    monkeypatch.setattr(loop.runner, "HarvestRunner", FakeRunner)

    out = loop.run_cycle(
        names_per_cycle=0,
        max_pages_per_cycle=50,
        offline_names=True,
        feedback=False,
        skip_resume=True,
        label="cat-test",
    )

    assert out["names_claimed"] == 0
    assert out["categories_claimed"] == 1
    assert out["urls_enqueued"] == 1
    assert ran == [out["run_id"]]
    assert len(fake.enqueued) == 1
    assert fake.enqueued[0]["seed"] == "Category:Farmers of India"
    assert fake.enqueued[0]["discovery_source"] == "commons_category"
    # Category seed rotates back to queued (never terminally "used").
    assert fake.category_seeds[0]["status"] == "queued"
    assert fake.finished_category_seeds == [{"id": 1, "hits": 1}]


def test_ensure_category_seed_pool_seeds_once(monkeypatch):
    fake = FakeStore()
    _patch_store(monkeypatch, fake)
    assert fake.category_seed_count() == 0
    inserted = loop._ensure_category_seed_pool()
    assert inserted > 100  # the broad pool, not just the 10-item narrow default
    assert fake.category_seed_count() == inserted
    # Calling again is a no-op — the pool already has rows.
    again = loop._ensure_category_seed_pool()
    assert again == 0
    assert fake.category_seed_count() == inserted


def test_http_get_from_session_adapts_get_json():
    calls = []

    class _Sess:
        def get_json(self, url, params):
            calls.append((url, params))
            return {"ok": True}

    fn = loop._http_get_from_session(_Sess())
    assert fn is not None
    result = fn("https://example.com", {"q": "x"})
    assert result == {"ok": True}
    assert calls == [("https://example.com", {"q": "x"})]


def test_http_get_from_session_none_for_plain_mock_without_get_json():
    class _NoGetJson:
        pass

    assert loop._http_get_from_session(_NoGetJson()) is None


def test_run_loop_resumes_inflight_run_before_new_work(monkeypatch):
    fake = FakeStore()
    fake.loop_state["name_loop"] = {
        "last_run_id": 55,
        "cycle": 3,
        "started_at": "2026-01-01T00:00:00+00:00",
        "first_cycle_at": "2026-01-01T00:00:00+00:00",
    }
    fake.runs[55] = {"id": 55, "status": "paused"}
    _patch_store(monkeypatch, fake)

    resumed = []

    def fake_resume(run_id, **kw):
        resumed.append(run_id)
        fake.runs[int(run_id)]["status"] = "completed"
        return f"Harvested run #{run_id}"

    monkeypatch.setattr(loop.runner, "resume", fake_resume)

    # Make run_cycle a no-op after resume so we only check the resume path.
    monkeypatch.setattr(
        loop,
        "run_cycle",
        lambda **kw: {
            "cycle": 4,
            "names_claimed": 0,
            "urls_enqueued": 0,
            "images_delta": 0,
            "human_delta": 0,
            "run_id": None,
        },
    )

    summary = loop.run_loop(cycles=1, sleep_seconds=0, stop_file="/tmp/no-such-stop-file-xyz")
    assert resumed == [55]
    assert "1 cycle" in summary


def test_source_error_inside_cycle_does_not_abort(monkeypatch):
    fake = FakeStore()
    fake.add_name_seeds([{"name": "Mary Kom", "source": "manual"}])
    _patch_store(monkeypatch, fake)
    monkeypatch.setattr(loop, "_refill_feedback", lambda **kw: {"inserted": 0})
    monkeypatch.setattr(
        loop,
        "_refill_wikidata",
        lambda **kw: {"inserted": 0, "offset": 0, "occupation_index": 0, "fetched": 0},
    )
    monkeypatch.setattr(loop, "_refill_variants", lambda **kw: {"inserted": 0})
    monkeypatch.setattr(loop.sources, "_default_session", lambda *a, **k: MagicMock())

    def boom(name, **kw):
        raise RuntimeError("source down")

    monkeypatch.setattr(loop.sources, "discover_name", boom)

    out = loop.run_cycle(names_per_cycle=1, skip_resume=True, feedback=False)
    assert out["names_claimed"] == 1
    assert out["urls_enqueued"] == 0
    assert any("discover" in e for e in out["errors"])
    # Seed still finished (hits=0).
    assert fake.finished_seeds[0]["hits"] == 0


def test_stop_file_and_cycle_cap_end_loop(monkeypatch, tmp_path):
    fake = FakeStore()
    _patch_store(monkeypatch, fake)
    calls = {"n": 0}

    def fake_cycle(**kw):
        calls["n"] += 1
        return {
            "cycle": calls["n"],
            "names_claimed": 1,
            "urls_enqueued": 0,
            "images_delta": 0,
            "human_delta": 0,
            "run_id": None,
        }

    monkeypatch.setattr(loop, "run_cycle", fake_cycle)
    monkeypatch.setattr(loop, "_resume_inflight", lambda *a, **k: None)

    # Cycle cap.
    summary = loop.run_loop(cycles=2, sleep_seconds=0, stop_file=str(tmp_path / "nope"))
    assert calls["n"] == 2
    assert "cycles=2" in summary

    # Stop file.
    calls["n"] = 0
    stop = tmp_path / "name_loop.stop"
    stop.write_text("stop\n", encoding="utf-8")
    summary2 = loop.run_loop(cycles=0, sleep_seconds=0, stop_file=str(stop))
    assert calls["n"] == 0
    assert "stop_file" in summary2


def test_feedback_leg_passes_found_names(monkeypatch):
    fake = FakeStore()
    fake.person_names_by_run[7] = ["Mary Kom", "Sania Mirza"]
    _patch_store(monkeypatch, fake)

    captured = {}

    def fake_build(**kw):
        captured.update(kw)
        return [
            NameSeed(name="Virat Kohli", gender="male", region="North", source="llm")
        ]

    monkeypatch.setattr(loop.namegen, "build_next_batch", fake_build)
    out = loop._refill_feedback(
        batch_size=5,
        previous_run_id=7,
        provider=None,
        offline_names=False,
        feedback=True,
    )
    assert captured["found"] == ["Mary Kom", "Sania Mirza"]
    assert out["inserted"] == 1
    assert any(s["name"] == "Virat Kohli" for s in fake.name_seeds)


def test_before_after_report_windowed_counts(monkeypatch):
    """DELTA is AFTER − BEFORE on equal-length windows; BEFORE rate matches that window."""
    fake = FakeStore()
    fake.loop_state["name_loop"] = {"first_cycle_at": "2026-08-01T00:00:00+00:00"}
    calls: list[dict] = []

    def fake_window(*, since=None, until=None):
        calls.append({"since": since, "until": until})
        # All-time BEFORE partition (until=pivot, no since) — large, long history.
        if until and not since:
            return {
                "images": 10000,
                "is_human": 3500,
                "human_named": 1200,
                "human_face_named": 1200,
                "occurrences": 40000,
                "pages": 600,
                "hosts": 250,
                "by_discovery_source": {},
                "top_seeds": [],
                "top_discovery_sources": [],
                "hours": 12.9,
                "human_per_hour": 263.722,  # misleading all-time rate — must not be used
                "since": since,
                "until": until,
            }
        # Equal-length BEFORE window ending at pivot (since + until both set).
        if since and until:
            return {
                "images": 20,
                "is_human": 10,
                "human_named": 4,
                "human_face_named": 3,
                "occurrences": 30,
                "pages": 8,
                "hosts": 3,
                "by_discovery_source": {},
                "top_seeds": [],
                "top_discovery_sources": [],
                "hours": 0.4,  # ~24 min
                "human_per_hour": 25.0,
                "since": since,
                "until": until,
            }
        # AFTER window (since=pivot only) — corpus grew vs equal before window.
        return {
            "images": 76,
            "is_human": 60,
            "human_named": 59,
            "human_face_named": 59,
            "occurrences": 126,
            "pages": 52,
            "hosts": 2,
            "by_discovery_source": {"openverse": 12, "commons_depicts": 8},
            "top_seeds": [{"seed": "Mary Kom", "count": 9}],
            "top_discovery_sources": [{"discovery_source": "openverse", "count": 15}],
            "hours": 0.4,  # same length as the comparable before window
            "human_per_hour": 150.0,
            "since": since,
            "until": until,
        }

    monkeypatch.setattr(loop.store, "loop_state_get", fake.loop_state_get)
    monkeypatch.setattr(loop.store, "corpus_window_stats", fake_window)

    report = loop.before_after_report()
    assert report["pivot"] == "2026-08-01T00:00:00+00:00"
    # All-time count lines preserved.
    assert report["before"]["images"] == 10000
    assert report["after"]["images"] == 76
    # Equal-length before window was queried (since + until).
    assert any(c["since"] and c["until"] for c in calls)
    assert report["before_comparable"] is not None
    assert report["before_comparable"]["images"] == 20
    # DELTA = AFTER − BEFORE (equal windows) — positive when the corpus grew.
    assert report["deltas"]["images"] == 76 - 20
    assert report["deltas"]["is_human"] == 60 - 10
    assert report["deltas"]["images"] > 0
    assert report["deltas"]["is_human"] > 0
    # BEFORE rate comes from the equal-length window, not all-time 263.722.
    assert report["before_human_per_hour"] == 25.0
    assert "last" in (report.get("before_rate_window_label") or "")
    assert "before pivot" in (report.get("before_rate_window_label") or "")
    assert report["after_by_discovery_source"]["openverse"] == 12
    assert report["after_top_seeds"][0]["seed"] == "Mary Kom"

    text = loop._format_before_after(report)
    assert "BEFORE:" in text and "AFTER:" in text
    assert "DELTA (AFTER − BEFORE):" in text
    assert "images=+56" in text  # 76 - 20
    assert "human=+50" in text  # 60 - 10
    assert "263.722" not in text  # must not print the misleading all-time rate
    assert "human/h (last" in text and "before pivot)=25.0" in text
    assert "openverse=12" in text


def test_before_after_report_no_data_in_equal_before_window(monkeypatch):
    """When the equal-length before window is empty, say so instead of a fake rate."""
    fake = FakeStore()
    fake.loop_state["name_loop"] = {"first_cycle_at": "2026-08-01T00:00:00+00:00"}

    def fake_window(*, since=None, until=None):
        if until and not since:
            return {
                "images": 5,
                "is_human": 2,
                "human_named": 0,
                "human_face_named": 0,
                "occurrences": 5,
                "pages": 2,
                "hosts": 1,
                "hours": 10.0,
                "human_per_hour": 0.2,
                "by_discovery_source": {},
                "top_seeds": [],
                "top_discovery_sources": [],
                "since": since,
                "until": until,
            }
        if since and until:
            return {
                "images": 0,
                "is_human": 0,
                "human_named": 0,
                "human_face_named": 0,
                "occurrences": 0,
                "pages": 0,
                "hosts": 0,
                "hours": 0.5,
                "human_per_hour": 0.0,
                "by_discovery_source": {},
                "top_seeds": [],
                "top_discovery_sources": [],
                "since": since,
                "until": until,
            }
        return {
            "images": 10,
            "is_human": 8,
            "human_named": 7,
            "human_face_named": 7,
            "occurrences": 12,
            "pages": 4,
            "hosts": 1,
            "hours": 0.5,
            "human_per_hour": 16.0,
            "by_discovery_source": {},
            "top_seeds": [],
            "top_discovery_sources": [],
            "since": since,
            "until": until,
        }

    monkeypatch.setattr(loop.store, "loop_state_get", fake.loop_state_get)
    monkeypatch.setattr(loop.store, "corpus_window_stats", fake_window)

    report = loop.before_after_report()
    assert report["before_human_per_hour"] is None
    assert report["before_rate_note"] and "no data" in report["before_rate_note"]
    assert report["deltas"]["is_human"] == 8 - 0  # AFTER − empty BEFORE window
    text = loop._format_before_after(report)
    assert "no data in equal-length window" in text
    assert "DELTA (AFTER − BEFORE):" in text
    assert "human=+8" in text


# ── CLI / tool surface ───────────────────────────────────────────────


def test_cli_name_loop_subcommands_dispatch(monkeypatch):
    from orchestrator.image_harvest import cli as harvest_cli

    calls = []

    def fake_handler(**kw):
        calls.append(kw)
        return "ok"

    monkeypatch.setattr(
        "orchestrator.tools.image_harvester._image_harvester", fake_handler
    )

    assert harvest_cli.main(["name-loop-status"]) == 0
    assert calls[-1]["action"] == "name_loop_status"

    assert harvest_cli.main(["name-loop-report", "--since", "2026-01-01"]) == 0
    assert calls[-1]["action"] == "name_loop_report"
    assert calls[-1]["since"] == "2026-01-01"

    assert harvest_cli.main(["name-loop", "--cycles", "1", "--offline-names"]) == 0
    assert calls[-1]["action"] == "name_loop"
    assert calls[-1]["cycles"] == 1
    assert calls[-1]["offline_names"] is True

    assert harvest_cli.main(["name-loop-seed", "--count", "5", "--offline"]) == 0
    assert calls[-1]["action"] == "name_seed_add"
    assert calls[-1]["count"] == 5


def test_tool_actions_registered():
    for a in ("name_loop", "name_loop_status", "name_loop_report", "name_seed_add"):
        assert a in _ACTIONS
    out = _image_harvester(action="name_loop_status")
    # Without DB this degrades gracefully to empty-ish status, not an error.
    assert out.startswith("error:") is False or "Name-loop" in out or "cycle=" in out


# ── schema guard ─────────────────────────────────────────────────────


_FORBIDDEN_SQL = [
    re.compile(
        r"(?i)\b(?:FROM|INTO|JOIN|UPDATE|TABLE|REFERENCES)\s+"
        r"(?:ONLY\s+)?(?!image_harvest\.)(?:memories|exchanges|conversations|"
        r"conversation_exchanges|meetings|entities|entity_aliases|relations|"
        r"episodes|procedures|actions|schedules|workflows|tasks|projects|"
        r"watchers|watcher_events)\b"
    ),
    re.compile(
        r"(?i)\b(?:memory|memories|tasks|schedules|workflows|conversations|"
        r"auth)\.[a-z_][a-z0-9_]*\b"
    ),
]


def test_schema_guard_covers_loop_and_new_store_helpers():
    root = Path(__file__).resolve().parents[2] / "image_harvest"
    offenders: list[str] = []
    for fname in ("namegen.py", "sources.py", "store.py", "loop.py"):
        text = (root / fname).read_text(encoding="utf-8")
        for pat in _FORBIDDEN_SQL:
            for m in pat.finditer(text):
                offenders.append(f"{fname}: {m.group(0)!r}")

    store_src = (root / "store.py").read_text(encoding="utf-8")
    for needle in ("name_seeds", "loop_state"):
        for m in re.finditer(
            rf"(?i)\b(?:FROM|INTO|UPDATE|JOIN|TABLE|REFERENCES)\s+"
            rf"(?:ONLY\s+)?([a-z_][a-z0-9_]*\.)?{needle}\b",
            store_src,
        ):
            schema = (m.group(1) or "").rstrip(".")
            if schema != "image_harvest":
                offenders.append(
                    f"store.py: {needle} not image_harvest-qualified: {m.group(0)!r}"
                )

    # New helpers must exist and stay image_harvest-qualified.
    assert "def person_names_for_run" in store_src
    assert "def corpus_window_stats" in store_src
    assert "FROM image_harvest.occurrences" in store_src
    assert "FROM image_harvest.images" in store_src

    loop_src = (root / "loop.py").read_text(encoding="utf-8")
    assert "def run_loop" in loop_src
    assert "def run_cycle" in loop_src
    assert "def before_after_report" in loop_src
    # No vision / image-byte model calls.
    assert "vision" not in loop_src.lower() or "never" in loop_src.lower()
    assert "base64" not in loop_src.lower()

    assert not offenders, "schema guard failed:\n" + "\n".join(offenders)


def test_effective_max_pages_covers_enqueue_with_headroom():
    # 10 names × 25 hits × 1.5 = 375; enqueue 302 → still 375; ceiling 400.
    assert loop.effective_max_pages(
        names_claimed=10, urls_enqueued=302, hits_per_name=25, ceiling=400
    ) == 375
    # Enqueue larger than derived need.
    assert loop.effective_max_pages(
        names_claimed=2, urls_enqueued=200, hits_per_name=25, ceiling=400
    ) == 200
    # Ceiling wins when need is huge.
    assert loop.effective_max_pages(
        names_claimed=50, urls_enqueued=10, hits_per_name=80, ceiling=400
    ) == 400


def test_run_cycle_max_pages_covers_enqueued_over_per_host(monkeypatch):
    """Even when enqueue count > a small per-host budget, max_pages covers it."""
    fake = FakeStore()
    fake.add_name_seeds(
        [{"name": f"Person {i}", "source": "manual"} for i in range(4)]
    )
    _patch_store(monkeypatch, fake)
    monkeypatch.setattr(loop, "_refill_feedback", lambda **kw: {"inserted": 0})
    monkeypatch.setattr(
        loop,
        "_refill_wikidata",
        lambda **kw: {"inserted": 0, "offset": 0, "occupation_index": 0, "fetched": 0},
    )
    monkeypatch.setattr(loop, "_refill_variants", lambda **kw: {"inserted": 0})
    monkeypatch.setattr(loop.sources, "_default_session", lambda *a, **k: MagicMock())
    monkeypatch.setenv("IMAGE_HARVEST_NAME_HITS_PER_NAME", "25")

    def fake_discover(name, **kw):
        # 40 URLs per name → 160 total, past a 40-per-host style budget.
        return [
            SourceHit(
                url=f"https://upload.wikimedia.org/wikipedia/commons/{name}/{j}.jpg",
                source="commons_search",
                seed=name,
                person_name=name,
            )
            for j in range(40)
        ]

    monkeypatch.setattr(loop.sources, "discover_name", fake_discover)

    started = []

    class FakeRunner:
        def __init__(self, **kw):
            pass

        def start_run(self, seeds, **kw):
            rid = fake._next_run
            fake._next_run += 1
            fake.runs[rid] = {"id": rid, "status": "running"}
            # Simulate leftovers if budget were too small — we assert budget isn't.
            fake._frontier_counts[rid] = {"pending": 0, "fetching": 0}
            started.append(kw)
            return rid, ""

        def run_until_done(self, run_id):
            fake.runs[int(run_id)]["status"] = "completed"
            return {}

    monkeypatch.setattr(loop.runner, "HarvestRunner", FakeRunner)

    out = loop.run_cycle(
        names_per_cycle=4,
        max_pages_per_cycle=400,  # ceiling
        skip_resume=True,
        feedback=False,
        label="budget",
    )
    assert out["urls_enqueued"] == 160
    # 4 * 25 * 1.5 = 150, but enqueue is 160 → max(150, 160) = 160
    assert started[0]["max_pages_override"] == 160
    assert out["max_pages_used"] == 160


def test_run_cycle_logs_pending_leftover(monkeypatch):
    fake = FakeStore()
    fake.add_name_seeds([{"name": "Mary Kom", "source": "manual"}])
    _patch_store(monkeypatch, fake)
    monkeypatch.setattr(loop, "_refill_feedback", lambda **kw: {"inserted": 0})
    monkeypatch.setattr(
        loop,
        "_refill_wikidata",
        lambda **kw: {"inserted": 0, "offset": 0, "occupation_index": 0, "fetched": 0},
    )
    monkeypatch.setattr(loop, "_refill_variants", lambda **kw: {"inserted": 0})
    monkeypatch.setattr(loop.sources, "_default_session", lambda *a, **k: MagicMock())
    monkeypatch.setattr(
        loop.sources,
        "discover_name",
        lambda name, **kw: [
            SourceHit(
                url=f"https://upload.wikimedia.org/wikipedia/commons/{i}.jpg",
                source="commons_search",
                seed=name,
                person_name=name,
            )
            for i in range(5)
        ],
    )

    class FakeRunner:
        def __init__(self, **kw):
            pass

        def start_run(self, seeds, **kw):
            rid = fake._next_run
            fake._next_run += 1
            fake.runs[rid] = {"id": rid, "status": "running"}
            fake._frontier_counts[rid] = {"pending": 284, "fetching": 0}
            return rid, ""

        def run_until_done(self, run_id):
            fake.runs[int(run_id)]["status"] = "completed"
            return {}

    monkeypatch.setattr(loop.runner, "HarvestRunner", FakeRunner)
    out = loop.run_cycle(
        names_per_cycle=1, max_pages_per_cycle=30, skip_resume=True, feedback=False
    )
    assert out["pending_leftover"] == 284


def test_apply_name_loop_host_budget_respects_operator(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_MAX_PAGES_PER_HOST", raising=False)
    monkeypatch.setenv("IMAGE_HARVEST_NAME_LOOP_PER_HOST", "150")
    assert loop.apply_name_loop_host_budget() is True
    assert os.environ["IMAGE_HARVEST_MAX_PAGES_PER_HOST"] == "150"
    # Second call / operator already set → do not overwrite.
    monkeypatch.setenv("IMAGE_HARVEST_MAX_PAGES_PER_HOST", "40")
    assert loop.apply_name_loop_host_budget() is False
    assert os.environ["IMAGE_HARVEST_MAX_PAGES_PER_HOST"] == "40"


def test_run_loop_sets_per_host_env_when_unset(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_MAX_PAGES_PER_HOST", raising=False)
    monkeypatch.setenv("IMAGE_HARVEST_NAME_LOOP_PER_HOST", "175")
    fake = FakeStore()
    _patch_store(monkeypatch, fake)
    monkeypatch.setattr(loop, "_resume_inflight", lambda *a, **k: None)
    monkeypatch.setattr(
        loop,
        "run_cycle",
        lambda **kw: {
            "cycle": 1,
            "names_claimed": 0,
            "urls_enqueued": 0,
            "images_delta": 0,
            "human_delta": 0,
            "run_id": None,
        },
    )
    loop.run_loop(cycles=1, sleep_seconds=0, stop_file="/tmp/no-such-stop-xyz")
    assert os.environ["IMAGE_HARVEST_MAX_PAGES_PER_HOST"] == "175"


def test_names_and_pages_defaults(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_NAME_LOOP_NAMES_PER_CYCLE", raising=False)
    monkeypatch.delenv("IMAGE_HARVEST_NAME_LOOP_MAX_PAGES", raising=False)
    monkeypatch.delenv("IMAGE_HARVEST_NAME_HITS_PER_NAME", raising=False)
    assert loop.names_per_cycle_default() == 40
    assert loop.max_pages_per_cycle_default() == 4000
    assert sources.hits_per_name_cap() == 25


def test_operator_scripts_exist_and_are_executable():
    scripts = (
        Path(__file__).resolve().parents[2]
        / "image_harvest"
        / "scripts"
    )
    for name in (
        "name_loop_start.sh",
        "name_loop_status.sh",
        "name_loop_stop.sh",
        "name_loop_resume.sh",
    ):
        path = scripts / name
        assert path.is_file(), name
        assert path.stat().st_mode & 0o111, f"{name} should be executable"
        text = path.read_text(encoding="utf-8")
        assert "/opt/aanya" in text
        assert ".venv/bin/python" in text


# ── INSTITUTION_SEEDS ────────────────────────────────────────────────────

# Confirmed dead via live curl testing on 2026-09-13 (403 blocks this
# project's UA, or 404 bad path) — must never reappear in the seed list.
_KNOWN_DEAD_INSTITUTION_HOSTS = (
    "pib.gov.in",
    "www.india.gov.in",
    "india.gov.in",
    "www.mygov.in",
    "mygov.in",
)


def test_institution_seeds_contains_no_known_dead_hosts():
    from urllib.parse import urlparse

    for url in loop.INSTITUTION_SEEDS:
        host = (urlparse(url).hostname or "").lower()
        assert host, f"unparseable institution seed URL: {url!r}"
        assert host not in _KNOWN_DEAD_INSTITUTION_HOSTS, (
            f"{url!r} uses a host verified dead on 2026-09-13 "
            "(403/404) — do not re-add without re-verifying live"
        )


def test_institution_seeds_are_well_formed_https_urls():
    assert len(loop.INSTITUTION_SEEDS) >= 5
    seen = set()
    for url in loop.INSTITUTION_SEEDS:
        assert url.startswith("https://"), url
        assert url not in seen, f"duplicate institution seed: {url!r}"
        seen.add(url)
