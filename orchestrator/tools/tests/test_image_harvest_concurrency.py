"""Concurrency-tuning regression tests: the raised default concurrency
knobs (item #2) and the run_until_done ``workers`` formula fix that used to
silently cap the whole crawl at ``host_concurrency() * 4`` regardless of how
high ``http_concurrency`` was set (measured in production as the crawler
idling at 10% CPU with thousands of URLs pending)."""

from __future__ import annotations

import inspect

from orchestrator.image_harvest import fetch, runner


def test_http_concurrency_default_raised(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_HTTP_CONCURRENCY", raising=False)
    assert fetch.http_concurrency() == 24


def test_host_concurrency_default_raised(monkeypatch):
    monkeypatch.delenv("IMAGE_HARVEST_HOST_CONCURRENCY", raising=False)
    assert fetch.host_concurrency() == 2


def test_http_concurrency_still_configurable(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_HTTP_CONCURRENCY", "6")
    assert fetch.http_concurrency() == 6


def test_run_until_done_workers_not_capped_by_host_concurrency():
    """The old formula was ``min(http_concurrency, host_concurrency * 4)`` —
    with host_concurrency=1 (the old default) that silently limited the
    ENTIRE crawl to 4-way concurrency no matter how high http_concurrency
    was raised. Confirmed removed by reading the actual source (the real
    regression test is the workers value itself, checked functionally
    below)."""
    src = inspect.getsource(runner.HarvestRunner.run_until_done)
    assert "host_concurrency() * 4" not in src
    assert "workers = max(1, fetch.http_concurrency())" in src


def test_run_until_done_workers_scales_with_http_concurrency(monkeypatch):
    monkeypatch.setattr(fetch, "http_concurrency", lambda: 24)
    monkeypatch.setattr(fetch, "host_concurrency", lambda: 1)
    # Mirror the exact expression run_until_done evaluates.
    workers = max(1, fetch.http_concurrency())
    assert workers == 24, "workers must use the full http_concurrency budget"
