"""Live-capacity admission (orchestrator/capacity.py)."""

from __future__ import annotations

import pytest

from orchestrator import capacity


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("AANYA_CAPACITY", "AANYA_CAPACITY_MEM_FLOOR_MB", "AANYA_CAPACITY_CODING_LOAD_CEILING"):
        monkeypatch.delenv(k, raising=False)
    capacity._reset_for_tests()
    yield
    capacity._reset_for_tests()


def _machine(monkeypatch, *, load1=1.0, free=6000, cpus=8, total=8192):
    monkeypatch.setattr(capacity, "sample", lambda: capacity.Sample(cpus, load1, total, free))


def test_idle_machine_admits(monkeypatch):
    _machine(monkeypatch)
    assert capacity.check("coding", 3) == (True, "")


def test_busy_cpu_queues_coding_agents(monkeypatch):
    _machine(monkeypatch, load1=8.5)  # 1.06 per core
    ok, why = capacity.check("coding", 1)
    assert not ok and "CPU busy" in why


def test_workers_tolerate_more_cpu_than_coding_agents(monkeypatch):
    _machine(monkeypatch, load1=8.5)
    assert capacity.check("worker", 2)[0]
    assert not capacity.check("coding", 2)[0]


def test_low_memory_queues(monkeypatch):
    _machine(monkeypatch, free=900)  # floor is max(512, 8% of 8 GB = 655)
    ok, why = capacity.check("coding", 1)
    assert not ok and "memory low" in why


def test_first_of_a_kind_always_admitted(monkeypatch):
    _machine(monkeypatch, load1=40, free=10)
    assert capacity.check("coding", 0) == (True, "")
    assert capacity.check("worker", 0) == (True, "")


def test_recent_admissions_count_before_measurements_catch_up(monkeypatch):
    _machine(monkeypatch, free=2000)
    assert capacity.check("coding", 1)[0]
    capacity.reserve("coding")
    capacity.reserve("coding")
    capacity.reserve("coding")  # 3 x 450 MB reserved, but `free` hasn't moved yet
    ok, why = capacity.check("coding", 4)
    assert not ok and "memory low" in why


def test_can_be_switched_off(monkeypatch):
    _machine(monkeypatch, load1=40, free=10)
    monkeypatch.setenv("AANYA_CAPACITY", "off")
    assert capacity.check("coding", 9)[0]


def test_real_measurement_is_sane():
    s = capacity._measure()
    assert s.cpus >= 1 and s.load1 >= 0
    if s.mem_free_mb is not None:
        assert 0 <= s.mem_free_mb <= (s.mem_total_mb or s.mem_free_mb)


def test_finished_work_stops_counting_against_capacity(monkeypatch):
    _machine(monkeypatch, free=2000)
    for _ in range(3):
        capacity.reserve("coding")
    assert not capacity.check("coding", 4)[0]
    for _ in range(3):
        capacity.release("coding")  # those three finished quickly
    assert capacity.check("coding", 1)[0]
    capacity.release("coding")  # nothing left to release: harmless
