"""Hermetic tests for the detached Instagram harvest runner.

No browser, no S3, no SSM: the tool module is mocked. What is asserted here is
the operational contract — detached-safe state, single-instance lock, stop
path, unbounded default, batched flushes and a clean final flush.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest

from orchestrator.tools import instagram_harvest_runner as runner


def _ns(tmp_path: Path, **over) -> argparse.Namespace:
    base = dict(
        start_username="seed_user",
        pacing_seconds=0.0,
        batch_size=2,
        max_profiles=3,
        max_frontier=1000,
        session_backoff=0.0,
        state_dir=str(tmp_path),
        log_file="",
        status=False,
        stop=False,
    )
    base.update(over)
    return argparse.Namespace(**base)


def _state_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(runner.STATE_DIR_ENV, str(tmp_path))


def _no_sleep(monkeypatch, *, stop_after_first=False, tmp_path: Path | None = None):
    """Replace the runner's stop-aware sleep so tests never wait in real time.

    ``stop_after_first`` makes the first sleep request a stop, which is how the
    idle path (everything visited, nothing left to walk) is exercised without
    spinning forever.
    """
    sleeps: list[float] = []

    def _sleep(seconds, stop):
        sleeps.append(float(seconds))
        # Only the long (idle / backoff) sleeps end the run, so the short
        # per-profile pacing sleeps still happen as normal.
        if stop_after_first and tmp_path is not None and float(seconds) >= 60:
            (tmp_path / "stop").write_text("stop requested\n")

    monkeypatch.setattr(runner, "_sleep", _sleep)
    return sleeps


def _mocks(monkeypatch, extracted, flushes, *, suggestions=True, hop=None):
    def _one(u, **kw):
        extracted.append(u)
        prof = {"username": u, "followers_count": 1, "posts_count": 1}
        if suggestions:
            prof["_suggestions"] = [f"{u}_next"]
        return prof

    def _flush(buffer, *, verify=True):
        assert verify is True, "runner must verify every batch"
        flushes.append([p["username"] for p in buffer])
        return None

    monkeypatch.setattr(runner.ip, "_extract_one", _one)
    monkeypatch.setattr(runner.ip, "_claim_own_tab", lambda force=False: ("https://www.instagram.com/", None))
    monkeypatch.setattr(runner.ip, "_pick_next_hop", lambda cur, res, vis: hop or (None, "none", None))
    monkeypatch.setattr(runner.ip, "_flush_buffer", _flush)


def test_cli_default_is_unbounded():
    args = runner.build_parser().parse_args([])
    assert args.max_profiles == 0, "no profile-count cap by default"
    assert args.batch_size == 0, "batch size falls back to the tool default"


def test_run_walks_batches_and_checkpoints(tmp_path, monkeypatch, capsys):
    _state_dir(tmp_path, monkeypatch)
    extracted: list[str] = []
    flushes: list[list[str]] = []
    _mocks(monkeypatch, extracted, flushes)
    sleeps = _no_sleep(monkeypatch)

    rc = runner.run(_ns(tmp_path))
    assert rc == 0
    assert extracted == ["seed_user", "seed_user_next", "seed_user_next_next"]
    assert sleeps == [0.0, 0.0, 0.0]
    # batch_size=2 → one full batch, then the final flush on the way out
    assert [len(b) for b in flushes] == [2, 1]

    state = json.loads((tmp_path / "state.json").read_text())
    assert sorted(state["visited"]) == sorted(extracted)
    assert state["stats"]["profiles_extracted"] == 3
    assert state["stats"]["profiles_stored"] == 3
    assert state["stats"]["batches"] == 2
    assert state["current"] == "seed_user_next_next"
    assert not (tmp_path / "runner.pid").exists(), "pidfile removed on clean exit"
    out = capsys.readouterr().out
    assert "stopped cleanly" in out
    assert "flushed 2 profile(s)" in out


def test_run_resumes_from_state_without_reseeding(tmp_path, monkeypatch):
    _state_dir(tmp_path, monkeypatch)
    (tmp_path / "state.json").write_text(
        json.dumps(
            {
                "visited": ["seed_user", "seed_user_next"],
                "frontier": ["fresh_lead"],
                "seeds": ["seed_user"],
                "stats": {"profiles_extracted": 2},
            }
        )
    )
    extracted: list[str] = []
    flushes: list[list[str]] = []
    _mocks(monkeypatch, extracted, flushes, suggestions=False)
    _no_sleep(monkeypatch)

    rc = runner.run(_ns(tmp_path, start_username="", max_profiles=1))
    assert rc == 0
    assert extracted == ["fresh_lead"], "resumes from the frontier, no re-walking"
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["stats"]["profiles_extracted"] == 3, "counters carry across runs"


def test_run_refuses_a_second_instance(tmp_path, monkeypatch, capsys):
    _state_dir(tmp_path, monkeypatch)
    extracted: list[str] = []
    _mocks(monkeypatch, extracted, [])

    lock = runner._acquire_lock()
    assert lock is not None
    try:
        rc = runner.run(_ns(tmp_path))
    finally:
        lock.close()
    assert rc == 3
    assert "refusing" in capsys.readouterr().out
    assert extracted == []


def test_lock_is_free_again_after_release(tmp_path, monkeypatch):
    _state_dir(tmp_path, monkeypatch)
    fh = runner._acquire_lock()
    assert runner._lock_held() is True
    fh.close()
    assert runner._lock_held() is False


def test_stop_file_ends_the_loop_cleanly(tmp_path, monkeypatch, capsys):
    _state_dir(tmp_path, monkeypatch)
    (tmp_path / "stop").write_text("stop requested\n")
    extracted: list[str] = []
    flushes: list[list[str]] = []
    _mocks(monkeypatch, extracted, flushes)
    sleeps = _no_sleep(monkeypatch)

    rc = runner.run(_ns(tmp_path))
    assert rc == 0
    assert extracted == [], "stopped before touching the browser"
    assert sleeps == []
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["stats"].get("stopped_at")
    assert "stopped cleanly (stop file)" in capsys.readouterr().out


def test_sigterm_handler_sets_the_stop_flag(tmp_path, monkeypatch):
    _state_dir(tmp_path, monkeypatch)
    stop = runner.Stop(tmp_path / "stop")
    stop.install()
    stop._handler(15, None)
    assert stop.requested() is True
    assert stop.is_set() is True
    assert "15" in (stop.reason or "")


def test_run_requires_a_seed_on_a_cold_start(tmp_path, monkeypatch, capsys):
    _state_dir(tmp_path, monkeypatch)
    rc = runner.run(_ns(tmp_path, start_username=""))
    assert rc == 2
    assert "no seed username" in capsys.readouterr().out


def test_run_survives_a_broken_step(tmp_path, monkeypatch, capsys):
    """One exploding profile must not kill the run."""
    _state_dir(tmp_path, monkeypatch)
    seen: list[str] = []
    flushes: list[list[str]] = []

    def _one(u, **kw):
        seen.append(u)
        if u == "seed_user":
            raise RuntimeError("browser exploded")
        return {"username": u, "followers_count": 1}

    monkeypatch.setattr(runner.ip, "_extract_one", _one)
    monkeypatch.setattr(runner.ip, "_claim_own_tab", lambda force=False: ("u", None))
    monkeypatch.setattr(runner.ip, "_pick_next_hop", lambda *a, **k: (None, "none", None))
    monkeypatch.setattr(
        runner.ip,
        "_flush_buffer",
        lambda buffer, verify=True: flushes.append([p["username"] for p in buffer]) or None,
    )
    sleeps = _no_sleep(monkeypatch, stop_after_first=True, tmp_path=tmp_path)
    # a tiny frontier so the loop hits the idle path right after the failure
    (tmp_path / "state.json").write_text(
        json.dumps({"seeds": ["seed_user", "second"], "frontier": ["seed_user", "second"]})
    )
    rc = runner.run(_ns(tmp_path, start_username="", max_profiles=2))
    assert rc == 0
    out = capsys.readouterr().out
    assert "loop error: RuntimeError: browser exploded" in out
    assert "second" in seen
    assert sleeps and sleeps[0] == 15.0, "failed step backs off before continuing"


def test_session_problem_pauses_and_reports(tmp_path, monkeypatch, capsys):
    _state_dir(tmp_path, monkeypatch)
    calls = {"n": 0}

    def _one(u, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"error": "login_wall", "message": "sign in please"}
        return {"username": u, "followers_count": 1}

    monkeypatch.setattr(runner.ip, "_extract_one", _one)
    monkeypatch.setattr(runner.ip, "_claim_own_tab", lambda force=False: ("u", None))
    monkeypatch.setattr(runner.ip, "_pick_next_hop", lambda *a, **k: (None, "none", None))
    monkeypatch.setattr(runner.ip, "_flush_buffer", lambda buffer, verify=True: None)
    monkeypatch.setattr(runner.ip, "_session_status", lambda: "status: browser is up but not signed in")
    _no_sleep(monkeypatch, stop_after_first=True, tmp_path=tmp_path)
    (tmp_path / "state.json").write_text(
        json.dumps({"seeds": ["seed_user", "second"], "frontier": ["seed_user", "second"]})
    )
    rc = runner.run(_ns(tmp_path, start_username="", session_backoff=0.0, max_profiles=1))
    assert rc == 0
    out = capsys.readouterr().out
    assert "SESSION PROBLEM (login_wall)" in out
    assert "session check: status:" in out


def test_run_idles_when_the_frontier_runs_dry(tmp_path, monkeypatch, capsys):
    """An exhausted graph idles and re-seeds — it never exits on its own."""
    _state_dir(tmp_path, monkeypatch)
    extracted: list[str] = []
    flushes: list[list[str]] = []
    _mocks(monkeypatch, extracted, flushes, suggestions=False)
    sleeps = _no_sleep(monkeypatch, stop_after_first=True, tmp_path=tmp_path)
    (tmp_path / "state.json").write_text(
        json.dumps({"seeds": ["only_one"], "frontier": ["only_one"]})
    )
    rc = runner.run(_ns(tmp_path, start_username="", max_profiles=0))
    assert rc == 0
    out = capsys.readouterr().out
    assert "frontier exhausted — re-seeding" in out
    assert "nothing left to walk" in out
    assert 300.0 in sleeps, "idles 5 minutes between re-seed attempts"


def test_status_and_stop_report_state(tmp_path, monkeypatch, capsys):
    _state_dir(tmp_path, monkeypatch)
    (tmp_path / "state.json").write_text(
        json.dumps({"visited": ["a", "b"], "frontier": ["c"], "stats": {"profiles_extracted": 9}})
    )
    assert runner.status() == 0
    out = capsys.readouterr().out
    assert "NOT RUNNING" in out
    assert "profiles_extracted: 9" in out

    # stop with no live pid: writes the stop file, cleans a stale pidfile
    (tmp_path / "runner.pid").write_text("999999")
    assert runner.stop_runner(wait_seconds=0.2) == 0
    assert (tmp_path / "stop").exists()
    assert not (tmp_path / "runner.pid").exists()


def test_state_checkpoint_is_atomic_and_complete(tmp_path, monkeypatch):
    _state_dir(tmp_path, monkeypatch)
    runner._save_state({"visited": ["x"], "stats": {"profiles_extracted": 1}})
    assert not (tmp_path / "state.json.tmp").exists()
    assert json.loads((tmp_path / "state.json").read_text())["visited"] == ["x"]
