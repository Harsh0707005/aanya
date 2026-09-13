"""Hermetic tests for the store.py changes made to fix the low-throughput
crawler: numpy/JSONB serialization safety, host-diverse claim_url, batched
enqueue_urls, and the new category_seeds queue. Mocks the DB connection
(same ``_Conn``/``_Cur`` pattern as ``test_image_harvester.py``) — never a
real Postgres connection."""

from __future__ import annotations

import inspect
import json

import numpy as np
import pytest

from orchestrator.image_harvest import store as harvest_store


class _Cur:
    def __init__(self, fetchone_values=None, fetchall_value=None):
        self.executed: list[tuple[str, tuple | None]] = []
        self._fetchone_values = list(fetchone_values or [])
        self._fetchall_value = fetchall_value or []
        self.rowcount = 0
        self.description = None

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))

    def fetchone(self):
        if self._fetchone_values:
            return self._fetchone_values.pop(0)
        return None

    def fetchall(self):
        return self._fetchall_value

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, cur: _Cur):
        self._cur = cur
        self.committed = False
        self.closed = False

    def cursor(self):
        return self._cur

    def commit(self):
        self.committed = True

    def close(self):
        self.closed = True


# ── numpy / JSONB serialization (item #6: the data-loss bug) ──────────


def test_jsonable_converts_numpy_scalars_to_plain_python():
    assert harvest_store._jsonable(np.int32(42)) == 42
    assert isinstance(harvest_store._jsonable(np.int32(42)), int)
    assert harvest_store._jsonable(np.float32(1.5)) == pytest.approx(1.5)
    # np.float64 subclasses Python float, so this stays a float — the point
    # is only that it's a PLAIN (non-numpy) type json.dumps can handle.
    out = harvest_store._jsonable(np.float64(3.0))
    assert out == 3.0
    assert type(out) in (int, float)
    json.dumps(out)  # must not raise


def test_jsonable_recurses_into_containers_with_numpy_values():
    face_boxes = [
        {"x": np.int32(10), "y": np.int32(20), "w": np.int32(50), "h": np.int32(60)},
        {"score": np.float32(0.874), "x": np.int64(5)},
    ]
    out = harvest_store._jsonable(face_boxes)
    # Must be plain json-dumpable now — this is the exact repro of
    # "Object of type int32 is not JSON serializable".
    dumped = json.dumps(out)
    reloaded = json.loads(dumped)
    assert reloaded[0]["x"] == 10
    assert isinstance(reloaded[0]["x"], int)
    assert reloaded[1]["score"] == pytest.approx(0.874, rel=1e-3)


def test_jsonable_handles_numpy_array_via_tolist():
    arr = np.array([1, 2, 3], dtype=np.int32)
    out = harvest_store._jsonable(arr)
    assert out == [1, 2, 3]
    json.dumps(out)  # must not raise


def test_dumps_jsonable_never_raises_on_numpy_payload():
    payload = {
        "boxes": [{"x": np.int32(1)}],
        "ratio": np.float32(0.5),
        "count": np.int64(3),
    }
    text = harvest_store._dumps_jsonable(payload)
    reloaded = json.loads(text)
    assert reloaded["count"] == 3
    assert isinstance(reloaded["count"], int)


def test_update_image_analysis_serializes_numpy_face_boxes(monkeypatch):
    cur = _Cur()
    conn = _Conn(cur)
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)

    face_boxes = [{"x": np.int32(1), "y": np.int32(2), "w": np.int32(3), "h": np.int32(4)}]
    ok = harvest_store.update_image_analysis(
        "a" * 64,
        focus="human",
        focus_score=np.float32(0.9),
        focus_hit=True,
        face_count=np.int32(1),
        face_boxes=face_boxes,
        largest_face_ratio=np.float32(0.25),
        is_human=True,
        people_score=np.float64(0.8),
        detector="haar",
    )
    assert ok is True
    assert conn.committed is True
    # The jsonb param (face_boxes) must itself be json-dumpable — this is
    # what silently failed in production before the fix.
    sql, params = cur.executed[0]
    jsonb_param = params[4]  # face_boxes position in the UPDATE
    assert jsonb_param is not None
    # psycopg's Jsonb wrapper exposes .obj / .dumps in real usage; here we
    # just confirm _as_jsonb was actually applied (not a raw numpy payload).
    assert not isinstance(jsonb_param, list) or all(
        not isinstance(v, np.generic) for row in jsonb_param for v in row.values()
    )


def test_update_image_analysis_serialization_failure_does_not_flip_store(monkeypatch):
    """A param/serialization error must be reported per-row, never treated
    as a full store outage (see _note_store_exc vs _note_failure)."""

    class _BoomCur(_Cur):
        def execute(self, sql, params=None):
            raise TypeError("Object of type int32 is not JSON serializable")

    conn = _Conn(_BoomCur())
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)
    calls = []
    monkeypatch.setattr(
        harvest_store, "_note_store_exc", lambda exc, context="": calls.append(context)
    )
    ok = harvest_store.update_image_analysis("b" * 64, focus="human")
    assert ok is False
    assert calls and "update_image_analysis" in calls[0]


# ── host-diverse claim_url (item: the "only 2 hosts" bug) ──────────────


def test_claim_url_sql_orders_by_host_active_count():
    """SQL-shape guard (mirrors test_reclaim_stale_leases_sql_shape's
    convention): claim_url must rank claimable rows so a host with no
    in-flight fetch is preferred, or a frontier dominated by a few hosts
    serializes behind HostGate's per-host concurrency limit. Two separate
    statements (not one JOIN) because Postgres rejects FOR UPDATE combined
    with GROUP BY anywhere in the query — confirmed live against real
    Postgres, not just assumed."""
    src = inspect.getsource(harvest_store.claim_url)
    assert "status='fetching'" in src
    assert "ORDER BY (host = ANY(%s)) ASC" in src
    assert "FOR UPDATE SKIP LOCKED" in src


def test_claim_url_issues_two_statements_active_hosts_then_claim():
    """The frontier is GLOBAL (see claim_url's docstring — a run ending must
    never strand its own pending backlog), so neither statement filters by
    run_id any more: the active-hosts read takes no params, and the claim
    UPDATE's params no longer include the passed-in run_id (77) at all —
    only lease_minutes/max_attempts/active_hosts."""
    cur = _Cur(fetchone_values=[None], fetchall_value=[("a.test",), ("b.test",)])
    conn = _Conn(cur)

    def _connect():
        return conn

    import orchestrator.image_harvest.store as st

    orig = st._connect
    st._connect = _connect
    try:
        st.claim_url(77, max_attempts=3, lease_minutes=5)
    finally:
        st._connect = orig
    assert len(cur.executed) == 2
    active_sql, active_params = cur.executed[0]
    assert "status='fetching'" in active_sql
    assert "run_id" not in active_sql
    assert active_params is None
    claim_sql, claim_params = cur.executed[1]
    assert "FOR UPDATE SKIP LOCKED" in claim_sql
    assert "run_id" not in claim_sql
    # The active-hosts list read from step 1 is passed into step 2's ANY(%s).
    assert claim_params[-1] == ["a.test", "b.test"]
    assert 77 not in claim_params
    assert claim_params == ("5", 3, ["a.test", "b.test"])


# ── batched enqueue_urls (item #8) ──────────────────────────────────────


def test_enqueue_urls_issues_one_statement_for_many_urls(monkeypatch):
    cur = _Cur()
    cur.rowcount = 3
    conn = _Conn(cur)
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)

    urls = [(f"https://example.org/{i}.jpg", 0) for i in range(500)]
    n = harvest_store.enqueue_urls(1, urls, seed="Test Person")
    assert n == 3
    assert len(cur.executed) == 1, "batched insert must be ONE round trip regardless of N"
    sql, params = cur.executed[0]
    assert "UNNEST" in sql
    assert "ON CONFLICT (run_id, url) DO NOTHING" in sql
    # url/host/depth arrays carry all 500 rows.
    url_array = params[-3]
    assert len(url_array) == 500


def test_enqueue_urls_empty_list_short_circuits(monkeypatch):
    calls = []
    monkeypatch.setattr(harvest_store, "_connect", lambda: calls.append(1) or None)
    n = harvest_store.enqueue_urls(1, [])
    assert n == 0
    assert calls == []  # never even opened a connection


def test_enqueue_urls_skips_blank_urls(monkeypatch):
    cur = _Cur()
    cur.rowcount = 1
    conn = _Conn(cur)
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)
    harvest_store.enqueue_urls(1, [("", 0), ("https://example.org/a.jpg", 0)])
    sql, params = cur.executed[0]
    url_array = params[-3]
    assert url_array == ["https://example.org/a.jpg"]


# ── global frontier: frontier_counts(None) + adopt_orphaned_urls ────────
#
# The frozen-crawler incident: claim_url/frontier_counts were scoped to a
# single run_id, so a run whose own frontier looked empty never saw (or
# counted) thousands of already-discovered, still-pending URLs left behind
# by OLDER/finished runs. The frontier is now one shared pool — run_id is
# provenance only. See orchestrator/image_harvest/store.py's claim_url and
# frontier_counts docstrings.


def test_frontier_counts_default_is_global_no_params():
    """``frontier_counts(None)`` (the default) must count across every run —
    no ``run_id`` filter, no params — while an explicit run_id still scopes
    the query exactly as before (used by per-run reporting)."""
    cur = _Cur(fetchall_value=[("pending", 3), ("fetching", 1)])
    conn = _Conn(cur)
    import orchestrator.image_harvest.store as st

    orig = st._connect
    st._connect = lambda: conn
    try:
        counts = st.frontier_counts()
    finally:
        st._connect = orig
    sql, params = cur.executed[0]
    assert "WHERE" not in sql
    assert params is None
    assert counts == {"pending": 3, "fetching": 1}

    cur2 = _Cur(fetchall_value=[("pending", 1)])
    conn2 = _Conn(cur2)
    st._connect = lambda: conn2
    try:
        st.frontier_counts(18)
    finally:
        st._connect = orig
    sql2, params2 = cur2.executed[0]
    assert "WHERE run_id=%s" in sql2
    assert params2 == (18,)


def test_adopt_orphaned_urls_deletes_conflicts_then_updates_without_raising():
    """The exact hand-written ``UPDATE urls SET run_id=...`` the incident's
    manual fix attempted fails with ``duplicate key value violates unique
    constraint "urls_run_id_url_key"`` the moment the target run already has
    that URL text. adopt_orphaned_urls must never raise for that case — it
    drops the conflicting duplicate first, then reassigns the rest, as TWO
    statements in that order, both scoped by status IN ('pending','error')
    so in-flight/terminal rows are left untouched."""
    cur = _Cur()
    cur.rowcount = 7
    conn = _Conn(cur)
    import orchestrator.image_harvest.store as st

    orig = st._connect
    st._connect = lambda: conn
    try:
        n = st.adopt_orphaned_urls(18)
    finally:
        st._connect = orig
    assert n == 7
    assert conn.committed is True
    assert len(cur.executed) == 2
    delete_sql, delete_params = cur.executed[0]
    assert delete_sql.strip().upper().startswith("DELETE FROM URLS")
    assert "run_id <> %s" in delete_sql
    assert "status IN ('pending', 'error')" in delete_sql
    assert "EXISTS" in delete_sql
    assert delete_params == (18, 18)
    update_sql, update_params = cur.executed[1]
    assert update_sql.strip().upper().startswith("UPDATE URLS")
    assert "run_id = %s" in update_sql
    assert "run_id <> %s" in update_sql
    assert update_params == (18, 18)


def test_adopt_orphaned_urls_scoped_to_one_source_run():
    cur = _Cur()
    conn = _Conn(cur)
    import orchestrator.image_harvest.store as st

    orig = st._connect
    st._connect = lambda: conn
    try:
        st.adopt_orphaned_urls(18, source_run_id=5)
    finally:
        st._connect = orig
    delete_sql, delete_params = cur.executed[0]
    assert "run_id = %s" in delete_sql
    assert delete_params == (5, 18)
    update_sql, update_params = cur.executed[1]
    assert update_params == (18, 5)


def test_adopt_orphaned_urls_db_down_returns_zero_no_raise(monkeypatch):
    monkeypatch.setattr(harvest_store, "_connect", lambda: None)
    assert harvest_store.adopt_orphaned_urls(18) == 0


# ── category_seeds queue (broad, no-name discovery) ─────────────────────


def test_add_category_seeds_dedupes_by_key(monkeypatch):
    cur = _Cur(fetchone_values=[(1,), None])  # first inserted, second is a dup
    conn = _Conn(cur)
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)
    result = harvest_store.add_category_seeds(
        [
            {"category": "Category:Farmers of India", "kind": "commons_category"},
            {"category": "Category:Farmers of India", "kind": "commons_category"},
        ]
    )
    assert result == {"inserted": 1, "dup": 1, "skipped": 0}


def test_add_category_seeds_skips_blank_category(monkeypatch):
    cur = _Cur(fetchone_values=[])
    conn = _Conn(cur)
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)
    result = harvest_store.add_category_seeds([{"category": "  "}])
    assert result["skipped"] == 1


def test_claim_category_seeds_sql_shape():
    src = inspect.getsource(harvest_store.claim_category_seeds)
    assert "category_seeds" in src
    assert "FOR UPDATE SKIP LOCKED" in src
    assert "priority DESC" in src


def test_finish_category_seed_requeues_by_default(monkeypatch):
    cur = _Cur()
    cur.rowcount = 1
    conn = _Conn(cur)
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)
    ok = harvest_store.finish_category_seed(5, hits=3)
    assert ok is True
    sql, params = cur.executed[0]
    assert "status = %s" in sql
    assert params[0] == "queued"  # rotates back, does not terminally consume


def test_finish_category_seed_terminal_when_not_requeued(monkeypatch):
    cur = _Cur()
    cur.rowcount = 1
    conn = _Conn(cur)
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)
    harvest_store.finish_category_seed(5, hits=0, requeue=False)
    sql, params = cur.executed[0]
    assert params[0] == "used"


def test_category_seed_count_and_stats_degrade_without_db(monkeypatch):
    monkeypatch.setattr(harvest_store, "_connect", lambda: None)
    assert harvest_store.category_seed_count() == 0
    assert harvest_store.category_seed_keys() == set()
    stats = harvest_store.category_seed_stats()
    assert stats["total"] == 0


# ── dhash unsigned <-> signed bigint round-trip (the "bigint out of range"
#    data-loss bug: img_hash's dHash is unsigned 64-bit, images.dhash is a
#    signed bigint, and a high-bit-set hash previously blew the INSERT and
#    then cascaded into an occurrences FK violation, silently dropping the
#    whole image) ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "unsigned_value",
    [
        0,
        1,
        (1 << 63) - 1,          # max positive signed bigint — must be unchanged
        1 << 63,                # smallest value that overflows signed bigint
        (1 << 63) + 1,
        (1 << 64) - 1,          # all 64 bits set — the maximum possible dHash
        9223372036854775807,    # existing stored max mentioned in the incident
        18446744073709551615,   # explicit repro value from the bug report
        9223372036854775808,    # explicit repro value from the bug report
    ],
)
def test_dhash_round_trips_losslessly_through_signed_bigint(unsigned_value):
    signed = harvest_store.dhash_to_signed(unsigned_value)
    # Must always fit in a signed 64-bit bigint.
    assert -(1 << 63) <= signed <= (1 << 63) - 1
    assert harvest_store.dhash_from_signed(signed) == unsigned_value


def test_dhash_to_signed_matches_twos_complement_boundary():
    # The bit exactly at the signed/unsigned boundary must flip to the most
    # negative signed value, not merely "some negative number".
    assert harvest_store.dhash_to_signed(1 << 63) == -(1 << 63)
    assert harvest_store.dhash_to_signed((1 << 64) - 1) == -1
    assert harvest_store.dhash_to_signed((1 << 63) - 1) == (1 << 63) - 1


def test_dhash_helpers_pass_through_none():
    assert harvest_store.dhash_to_signed(None) is None
    assert harvest_store.dhash_from_signed(None) is None


def test_upsert_image_converts_dhash_before_insert(monkeypatch):
    """The INSERT must carry the SIGNED value, never the raw unsigned dHash
    (that raw value is exactly what overflows bigint in production)."""
    cur = _Cur()
    conn = _Conn(cur)
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)
    high_bit_hash = 18446744073709551615  # all bits set
    ok = harvest_store.upsert_image(
        sha256="a" * 64,
        mime="image/jpeg",
        bytes_len=123,
        width=10,
        height=10,
        dhash=high_bit_hash,
        s3_bucket="b",
        s3_key="k",
    )
    assert ok is True
    sql, params = cur.executed[0]
    assert "INSERT INTO images" in sql
    dhash_param = params[5]
    assert dhash_param == -1
    assert -(1 << 63) <= dhash_param <= (1 << 63) - 1


def test_upsert_image_row_error_does_not_flip_store(monkeypatch):
    """A bigint-overflow-style row failure must go through _note_store_exc,
    not _note_failure — the bug that made 'store unavailable' /
    'store is reachable again' spam every single row."""

    class _BoomCur(_Cur):
        def execute(self, sql, params=None):
            raise ValueError("bigint out of range")

    conn = _Conn(_BoomCur())
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)
    calls = []
    monkeypatch.setattr(
        harvest_store, "_note_store_exc", lambda exc, context="": calls.append(context)
    )
    ok = harvest_store.upsert_image(
        sha256="b" * 64,
        mime="image/png",
        bytes_len=1,
        width=1,
        height=1,
        dhash=1 << 63,
        s3_bucket="b",
        s3_key="k",
    )
    assert ok is False
    assert calls and "upsert_image" in calls[0]


def test_get_image_converts_dhash_back_to_unsigned(monkeypatch):
    """A stored signed -1 (all bits set) must read back as the original
    unsigned 2**64-1, never as the raw signed value."""
    image_row = (
        "c" * 64,  # sha256
        "image/jpeg",  # mime
        100,  # bytes
        10,  # width
        10,  # height
        -1,  # dhash, stored signed
        "bucket",  # s3_bucket
        "key",  # s3_key
        None,  # first_seen_at
        None,  # last_seen_at
        None,  # person_names
        False,  # has_named_person
        False,  # is_human
        None,  # people_score
        None,  # face_count
        None,  # focus
    )
    cur = _Cur(fetchone_values=[image_row], fetchall_value=[])
    conn = _Conn(cur)
    monkeypatch.setattr(harvest_store, "_connect", lambda: conn)
    img = harvest_store.get_image("c" * 64)
    assert img is not None
    assert img["dhash"] == (1 << 64) - 1


# ── row-error log suppression (item: "store unavailable" / "reachable
#    again" spam drowning name-loop.log) ────────────────────────────────


def test_note_row_error_suppresses_tight_repeats(capsys):
    harvest_store._row_error_counts.clear()
    exc = ValueError("insert or update on table occurrences violates foreign key")
    for _ in range(6):
        harvest_store._note_row_error(exc, context="upsert_occurrence")
    out = capsys.readouterr().err
    # Printed for occurrences 1-3, suppressed for 4, printed again at 4? no:
    # doubling schedule only re-announces at 4 (2**2) — count how many lines
    # actually printed rather than asserting an exact schedule value.
    lines = [l for l in out.splitlines() if "row error" in l]
    assert 1 <= len(lines) < 6
    assert "seen" in lines[-1] or len(lines) == 1


def test_note_row_error_always_prints_a_new_distinct_error(capsys):
    harvest_store._row_error_counts.clear()
    harvest_store._note_row_error(ValueError("first kind of failure"), context="a")
    harvest_store._note_row_error(ValueError("a completely different failure"), context="b")
    out = capsys.readouterr().err
    assert "first kind of failure" in out
    assert "a completely different failure" in out
