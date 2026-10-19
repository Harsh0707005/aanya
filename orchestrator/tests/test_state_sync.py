"""Tests for bidirectional Postgres state sync (orchestrator.state_sync).

Uses the real Postgres when DATABASE_URL is set. Every test row is marked
``sync-test-<uuid>`` and deleted in fixture teardown — never touches real
user data. Without a usable DB the suite skips cleanly.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orchestrator import state_sync as ss


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


@pytest.fixture
def sync_env(tmp_path, monkeypatch):
    """Isolated state file + marker tracking for cleanup."""
    monkeypatch.setenv("AANYA_STATE_DIR", str(tmp_path))
    marker = f"sync-test-{uuid.uuid4().hex[:10]}"
    tracked: dict[str, list] = {
        "conversations": [],
        "exchanges": [],
        "memories": [],
        "entities": [],
        "entity_aliases": [],
        "projects": [],
        "lessons": [],
        "procedures": [],
        "actions": [],
    }
    yield marker, tracked, tmp_path / "sync_state.json"

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                if tracked["actions"]:
                    cur.execute(
                        "DELETE FROM actions WHERE id = ANY(%s)",
                        (tracked["actions"],),
                    )
                if tracked["exchanges"]:
                    cur.execute(
                        "DELETE FROM actions WHERE exchange_id = ANY(%s)",
                        (tracked["exchanges"],),
                    )
                    cur.execute(
                        "DELETE FROM memories WHERE source_exchange_id = ANY(%s)",
                        (tracked["exchanges"],),
                    )
                    cur.execute(
                        "DELETE FROM exchanges WHERE id = ANY(%s)",
                        (tracked["exchanges"],),
                    )
                if tracked["memories"]:
                    cur.execute(
                        "DELETE FROM memory_entities WHERE memory_id = ANY(%s)",
                        (tracked["memories"],),
                    )
                    cur.execute(
                        "DELETE FROM memories WHERE id = ANY(%s)",
                        (tracked["memories"],),
                    )
                if tracked["entity_aliases"]:
                    cur.execute(
                        "DELETE FROM entity_aliases WHERE id = ANY(%s)",
                        (tracked["entity_aliases"],),
                    )
                if tracked["entities"]:
                    cur.execute(
                        "DELETE FROM entity_aliases WHERE entity_id = ANY(%s)",
                        (tracked["entities"],),
                    )
                    cur.execute(
                        "DELETE FROM memory_entities WHERE entity_id = ANY(%s)",
                        (tracked["entities"],),
                    )
                    cur.execute(
                        "DELETE FROM relations WHERE from_entity_id = ANY(%s) "
                        "OR to_entity_id = ANY(%s)",
                        (tracked["entities"], tracked["entities"]),
                    )
                    cur.execute(
                        "DELETE FROM entities WHERE id = ANY(%s)",
                        (tracked["entities"],),
                    )
                if tracked["projects"]:
                    cur.execute(
                        "DELETE FROM projects WHERE id = ANY(%s)",
                        (tracked["projects"],),
                    )
                if tracked["lessons"]:
                    cur.execute(
                        "DELETE FROM lessons WHERE id = ANY(%s)",
                        (tracked["lessons"],),
                    )
                if tracked["procedures"]:
                    cur.execute(
                        "DELETE FROM procedures WHERE id = ANY(%s)",
                        (tracked["procedures"],),
                    )
                if tracked["conversations"]:
                    cur.execute(
                        "DELETE FROM exchanges WHERE conversation_id = ANY(%s)",
                        (tracked["conversations"],),
                    )
                    cur.execute(
                        "DELETE FROM conversations WHERE id = ANY(%s)",
                        (tracked["conversations"],),
                    )
                # Also catch any leftover by marker title/content/query.
                cur.execute(
                    "DELETE FROM conversations WHERE title LIKE %s",
                    (f"{marker}%",),
                )
                cur.execute(
                    "DELETE FROM exchanges WHERE query LIKE %s",
                    (f"{marker}%",),
                )
                cur.execute(
                    "DELETE FROM memories WHERE content LIKE %s",
                    (f"{marker}%",),
                )
                cur.execute(
                    "DELETE FROM entities WHERE name LIKE %s",
                    (f"{marker}%",),
                )
                cur.execute(
                    "DELETE FROM projects WHERE name LIKE %s",
                    (f"{marker}%",),
                )
                cur.execute(
                    "DELETE FROM lessons WHERE lesson LIKE %s",
                    (f"{marker}%",),
                )
                cur.execute(
                    "DELETE FROM procedures WHERE steps::text LIKE %s",
                    (f"%{marker}%",),
                )
            conn.commit()
    except Exception:
        pass


def _conn():
    import psycopg

    return psycopg.connect(os.environ["DATABASE_URL"])


def test_tables_config_excludes_memory_state_and_schedules():
    assert "memory_state" not in ss.TABLES
    assert "schedules" not in ss.TABLES
    assert "conversations" in ss.TABLES
    assert "memories" in ss.TABLES
    assert ss.TABLES["entity_aliases"]["mode"] == "reconcile"
    assert "never deletes" in ss.__doc__.lower() or "NEVER deletes" in ss.__doc__


def test_row_to_jsonable_stringifies_uuid_values():
    import json
    import uuid

    uid = uuid.UUID("9f5b6f75-0000-0000-0000-000000000000")
    row = {
        "id": "5",
        "user_id": uid,                       # non-PK UUID column
        "title": "hi",
        "tags": [uuid.UUID("11111111-0000-0000-0000-000000000000"), "x"],
    }
    out = ss.row_to_jsonable(row)
    assert out["user_id"] == str(uid)
    assert out["tags"][0] == "11111111-0000-0000-0000-000000000000"
    # The whole payload must be serializable the way requests.post serializes it
    # (stdlib json, no default=str) — this is what actually broke `aanya sync`.
    json.dumps({"push": {"t": [out]}})


def test_sync_only_restricts_to_subset(monkeypatch):
    monkeypatch.setenv("AANYA_SYNC_ONLY", "memory_entities, entity_aliases")
    t = ss._active_tables()
    assert set(t) == {"memory_entities", "entity_aliases"}
    # An all-unknown list must never empty the set (would sync nothing silently).
    monkeypatch.setenv("AANYA_SYNC_ONLY", "nope, alsobad")
    assert "memories" in ss._active_tables()


def test_fingerprint_ignores_timestamp_columns():
    row_a = {
        "id": "1",
        "title": "hello",
        "source": "tui",
        "created_at": "2020-01-01T00:00:00+00:00",
        "updated_at": "2020-01-01T00:00:00+00:00",
    }
    row_b = {
        "id": "1",
        "title": "hello",
        "source": "tui",
        "created_at": "2024-06-01T00:00:00+00:00",
        "updated_at": "2025-01-01T00:00:00+00:00",
    }
    assert ss.fingerprint(row_a, "conversations") == ss.fingerprint(row_b, "conversations")
    row_c = dict(row_a, title="different")
    assert ss.fingerprint(row_a, "conversations") != ss.fingerprint(row_c, "conversations")


def test_effective_ts_fallbacks():
    # Prefer configured ts col.
    row = {
        "updated_at": "2024-01-02T00:00:00+00:00",
        "created_at": "2020-01-01T00:00:00+00:00",
    }
    assert ss.effective_ts(row, "conversations").year == 2024
    # Fall back to created_at when ts col null.
    row2 = {"updated_at": None, "created_at": "2021-05-01T00:00:00+00:00"}
    assert ss.effective_ts(row2, "conversations").year == 2021
    # Epoch when nothing present (procedures-style).
    assert ss.effective_ts({}, "procedures") == ss._EPOCH


def test_engine_has_no_delete_path():
    """Hard invariant: the sync engine never issues DELETE/DROP/TRUNCATE."""
    src = Path(ss.__file__).read_text()
    # Strip the module docstring + comments that mention the word.
    body = src.split('"""', 2)[-1] if ss.__file__ else src
    for forbidden in ("DELETE FROM", "DROP TABLE", "TRUNCATE"):
        assert forbidden not in body


@requires_db
def test_apply_rows_inserts_new_and_is_idempotent(sync_env):
    marker, tracked, state_path = sync_env
    cid = f"{marker}-conv"
    tracked["conversations"].append(cid)
    state = ss.empty_state()
    now = datetime.now(timezone.utc).isoformat()
    row = {
        "id": cid,
        "title": f"{marker} hello",
        "source": "tui",
        "created_at": now,
        "updated_at": now,
    }
    with _conn() as conn:
        r1 = ss.apply_rows(conn, "conversations", [row], state)
        conn.commit()
        assert r1["applied"] == 1
        assert state["map"]["conversations"][cid] == cid

        # Second apply of the same row: fingerprint match → no write.
        r2 = ss.apply_rows(conn, "conversations", [row], state)
        conn.commit()
        assert r2["applied"] == 0
        assert r2["skipped"] == 1

        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM conversations WHERE id = %s", (cid,))
            assert cur.fetchone()[0] == 1


@requires_db
def test_apply_rows_lww_newer_wins_older_kept(sync_env):
    marker, tracked, state_path = sync_env
    cid = f"{marker}-lww"
    tracked["conversations"].append(cid)
    t0 = datetime(2024, 1, 1, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=1)
    t2 = t0 + timedelta(hours=2)

    local = {
        "id": cid,
        "title": f"{marker} local",
        "source": "tui",
        "created_at": t0.isoformat(),
        "updated_at": t1.isoformat(),
    }
    newer = {
        "id": cid,
        "title": f"{marker} remote-newer",
        "source": "tui",
        "created_at": t0.isoformat(),
        "updated_at": t2.isoformat(),
    }
    older = {
        "id": cid,
        "title": f"{marker} remote-older",
        "source": "tui",
        "created_at": t0.isoformat(),
        "updated_at": t0.isoformat(),
    }

    state = ss.empty_state()
    with _conn() as conn:
        ss.apply_rows(conn, "conversations", [local], state)
        conn.commit()

        # Newer remote overwrites.
        ss.apply_rows(conn, "conversations", [newer], state)
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT title FROM conversations WHERE id = %s", (cid,))
            assert cur.fetchone()[0] == f"{marker} remote-newer"

        # Older remote does NOT destroy local (now the newer content).
        before_map = dict(state["map"]["conversations"])
        ss.apply_rows(conn, "conversations", [older], state)
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT title FROM conversations WHERE id = %s", (cid,))
            assert cur.fetchone()[0] == f"{marker} remote-newer"
        assert state["map"]["conversations"] == before_map or cid in state["map"]["conversations"]


@requires_db
def test_apply_rows_id_collision_different_content_maps(sync_env):
    """Same integer id, different content, remote newer → in-place LWW update."""
    marker, tracked, _ = sync_env
    state = ss.empty_state()
    now = datetime.now(timezone.utc)
    older = now - timedelta(days=1)

    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO entities (name, type, summary, created_at, updated_at)
                VALUES (%s, 'project', 'local summary', %s, %s)
                RETURNING id
                """,
                (f"{marker}-ent", older, older),
            )
            eid = cur.fetchone()[0]
            tracked["entities"].append(eid)
        conn.commit()

        remote = {
            "id": str(eid),
            "name": f"{marker}-ent",
            "type": "project",
            "summary": "remote summary rewritten",
            "created_at": older.isoformat(),
            "updated_at": now.isoformat(),
        }
        result = ss.apply_rows(conn, "entities", [remote], state)
        conn.commit()
        assert result["applied"] == 1
        with conn.cursor() as cur:
            cur.execute("SELECT summary FROM entities WHERE id = %s", (eid,))
            assert cur.fetchone()[0] == "remote summary rewritten"
        assert state["map"]["entities"][str(eid)] == str(eid)


@requires_db
def test_apply_rows_preserves_cross_refs_via_map(sync_env):
    marker, tracked, _ = sync_env
    state = ss.empty_state()
    now = datetime.now(timezone.utc).isoformat()
    cid = f"{marker}-cref"
    tracked["conversations"].append(cid)

    with _conn() as conn:
        ss.apply_rows(
            conn,
            "conversations",
            [
                {
                    "id": cid,
                    "title": f"{marker} cref",
                    "source": "tui",
                    "created_at": now,
                    "updated_at": now,
                }
            ],
            state,
        )
        # Use a high explicit exchange id unlikely to collide with live data.
        with conn.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(id), 0) + 50000 FROM exchanges")
            eid = cur.fetchone()[0]
        tracked["exchanges"].append(eid)
        ex_row = {
            "id": str(eid),
            "provider": "test",
            "model": "test",
            "query": f"{marker} q",
            "response": "r",
            "created_at": now,
            "actions": None,
            "source": "test",
            "conversation_id": cid,
        }
        ss.apply_rows(conn, "exchanges", [ex_row], state)
        conn.commit()

        with conn.cursor() as cur:
            cur.execute(
                "SELECT conversation_id FROM exchanges WHERE id = %s", (eid,)
            )
            assert cur.fetchone()[0] == cid


@requires_db
def test_watermark_fetch_only_returns_newer_rows(sync_env):
    marker, tracked, _ = sync_env
    now = datetime.now(timezone.utc)
    older = now - timedelta(hours=2)
    newer = now - timedelta(minutes=1)
    cid_old = f"{marker}-wm-old"
    cid_new = f"{marker}-wm-new"
    tracked["conversations"].extend([cid_old, cid_new])

    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO conversations (id, title, source, created_at, updated_at)
                VALUES (%s, %s, 'tui', %s, %s), (%s, %s, 'tui', %s, %s)
                """,
                (
                    cid_old,
                    f"{marker} old",
                    older,
                    older,
                    cid_new,
                    f"{marker} new",
                    newer,
                    newer,
                ),
            )
        conn.commit()

        rows = ss.fetch_changed_rows(
            conn, "conversations", older.isoformat()
        )
        ids = {r["id"] for r in rows}
        assert cid_new in ids
        assert cid_old not in ids


@requires_db
def test_apply_push_commits_despite_open_implicit_transaction(sync_env):
    """Regression: apply_push must persist even when conn already has an open tx.

    Client run_sync does SELECTs (collect_push_payload) before apply_push on the
    same connection. That leaves transaction_status=INTRANS (2), so
    ``with conn.transaction()`` is only a SAVEPOINT. Without an explicit commit,
    closing the connection rolls the applied rows back — silent data loss.
    """
    marker, tracked, _ = sync_env
    cid = f"{marker}-implicit-tx"
    tracked["conversations"].append(cid)
    now = datetime.now(timezone.utc).isoformat()
    row = {
        "id": cid,
        "title": f"{marker} implicit-tx",
        "source": "tui",
        "created_at": now,
        "updated_at": now,
    }
    state = ss.empty_state()

    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone()[0] == 1
        # psycopg3: INTRANS == 2 after any statement with autocommit off.
        assert conn.info.transaction_status == 2

        counts = ss.apply_push(conn, {"conversations": [row]}, state)
        assert counts.get("conversations", {}).get("applied", 0) == 1
        # Close WITHOUT an extra commit — apply_push itself must have committed.
        conn.close()
    finally:
        if not conn.closed:
            conn.close()

    with _conn() as verify:
        with verify.cursor() as cur:
            cur.execute(
                "SELECT title FROM conversations WHERE id = %s", (cid,)
            )
            found = cur.fetchone()
        assert found is not None, "applied row was rolled back on conn.close"
        assert found[0] == f"{marker} implicit-tx"


@requires_db
def test_apply_push_on_fresh_connection_persists_and_is_idempotent(sync_env):
    """Fresh connection (no prior SELECT) — apply_push still commits; re-apply skips."""
    marker, tracked, _ = sync_env
    cid = f"{marker}-fresh-push"
    tracked["conversations"].append(cid)
    now = datetime.now(timezone.utc).isoformat()
    row = {
        "id": cid,
        "title": f"{marker} fresh-push",
        "source": "tui",
        "created_at": now,
        "updated_at": now,
    }
    state = ss.empty_state()

    with _conn() as conn:
        assert conn.info.transaction_status == 0  # IDLE
        r1 = ss.apply_push(conn, {"conversations": [row]}, state)
        assert r1.get("conversations", {}).get("applied", 0) == 1
        r2 = ss.apply_push(conn, {"conversations": [row]}, state)
        assert r2.get("conversations", {}).get("applied", 0) == 0
        assert r2.get("conversations", {}).get("skipped", 0) == 1

    with _conn() as verify:
        with verify.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM conversations WHERE id = %s", (cid,)
            )
            assert cur.fetchone()[0] == 1


@requires_db
def test_handle_sync_request_busy_returns_409(sync_env):
    marker, _, state_path = sync_env
    code, body = ss.handle_sync_request(
        {"state": {"received": {}, "map": {}}, "push": {}},
        is_idle=False,
        state_file=state_path,
    )
    assert code == 409
    assert body.get("error") == "busy"


@requires_db
def test_handle_sync_request_applies_push_and_returns_pull(sync_env):
    marker, tracked, state_path = sync_env
    now = datetime.now(timezone.utc).isoformat()
    cid = f"{marker}-srv"
    tracked["conversations"].append(cid)

    code, body = ss.handle_sync_request(
        {
            "state": {"received": {}, "map": {}},
            "push": {
                "conversations": [
                    {
                        "id": cid,
                        "title": f"{marker} from-client",
                        "source": "tui",
                        "created_at": now,
                        "updated_at": now,
                    }
                ]
            },
        },
        is_idle=True,
        state_file=state_path,
    )
    assert code == 200
    assert body["ok"] is True
    assert body["applied"].get("conversations", {}).get("applied", 0) >= 1
    assert "pull" in body
    assert "server_max_ts" in body
    assert "server_state" in body

    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT title FROM conversations WHERE id = %s", (cid,))
            assert cur.fetchone()[0] == f"{marker} from-client"


@requires_db
def test_procedures_watermark_uses_last_seen_at(sync_env):
    """procedures has no created_at — watermark is last_seen_at via COALESCE."""
    marker, tracked, _ = sync_env
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    newer = datetime.now(timezone.utc)
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO procedures (steps, support_count, last_seen_at)
                VALUES (%s, 1, %s), (%s, 1, %s)
                RETURNING id, last_seen_at
                """,
                (
                    json.dumps([f"{marker}-old"]),
                    old,
                    json.dumps([f"{marker}-new"]),
                    newer,
                ),
            )
            rows_ins = cur.fetchall()
            for r in rows_ins:
                tracked["procedures"].append(r[0])
            old_id = rows_ins[0][0]
            new_id = rows_ins[1][0]
        conn.commit()

        fetched = ss.fetch_changed_rows(conn, "procedures", old.isoformat())
        ids = {str(r["id"]) for r in fetched}
        assert str(new_id) in ids
        assert str(old_id) not in ids


@requires_db
def test_entity_aliases_lower_collision_does_not_abort_batch(sync_env):
    """Regression: lower(alias) unique collision must not abort the transaction.

    Live failure: one colliding entity_aliases row aborted the whole /sync
    transaction ("current transaction is aborted") so later rows never applied.
    """
    marker, tracked, _ = sync_env
    state = ss.empty_state()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO entities (name, type, summary)
                VALUES (%s, 'project', 'sync-test'), (%s, 'project', 'sync-test')
                RETURNING id
                """,
                (f"{marker}-ent-a", f"{marker}-ent-b"),
            )
            eid_a, eid_b = [r[0] for r in cur.fetchall()]
            tracked["entities"].extend([eid_a, eid_b])
            cur.execute(
                """
                INSERT INTO entity_aliases (entity_id, alias)
                VALUES (%s, %s)
                RETURNING id
                """,
                (eid_a, f"{marker}-Alias"),
            )
            local_alias_id = cur.fetchone()[0]
            tracked["entity_aliases"].append(local_alias_id)
            cur.execute("SELECT COALESCE(MAX(id), 0) + 90000 FROM entity_aliases")
            remote_collide_id = cur.fetchone()[0]
            cur.execute("SELECT COALESCE(MAX(id), 0) + 90001 FROM entity_aliases")
            remote_ok_id = cur.fetchone()[0]
        conn.commit()
        tracked["entity_aliases"].extend([remote_collide_id, remote_ok_id])

        batch = [
            {
                "id": str(remote_collide_id),
                "entity_id": str(eid_a),
                "alias": f"{marker}-alias",  # lower() collides with local
            },
            {
                "id": str(remote_ok_id),
                "entity_id": str(eid_b),
                "alias": f"{marker}-other-ok",
            },
        ]
        result = ss.apply_rows(conn, "entity_aliases", batch, state)
        conn.commit()

        assert result["applied"] >= 1
        assert str(remote_ok_id) in state["map"]["entity_aliases"]
        assert state["map"]["entity_aliases"][str(remote_collide_id)] == str(
            local_alias_id
        )

        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM entity_aliases WHERE id = %s",
                (remote_ok_id,),
            )
            assert cur.fetchone()[0] == 1
            cur.execute(
                "SELECT COUNT(*) FROM entity_aliases WHERE lower(alias) = lower(%s)",
                (f"{marker}-Alias",),
            )
            assert cur.fetchone()[0] == 1
            # Transaction still usable — a SELECT after the conflict must work.
            cur.execute("SELECT 1")
            assert cur.fetchone()[0] == 1

        # Re-applying the same batch is a no-op (idempotent).
        before_count = None
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM entity_aliases WHERE alias LIKE %s",
                (f"{marker}%",),
            )
            before_count = cur.fetchone()[0]
        r2 = ss.apply_rows(conn, "entity_aliases", batch, state)
        conn.commit()
        assert r2["applied"] == 0
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM entity_aliases WHERE alias LIKE %s",
                (f"{marker}%",),
            )
            assert cur.fetchone()[0] == before_count


@requires_db
def test_entity_aliases_content_dedup_maps_to_existing(sync_env):
    """Reconcile content-dedup: Foo already local → incoming foo maps, no insert."""
    marker, tracked, _ = sync_env
    state = ss.empty_state()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO entities (name, type, summary)
                VALUES (%s, 'project', 'sync-test')
                RETURNING id
                """,
                (f"{marker}-dedup-ent",),
            )
            eid = cur.fetchone()[0]
            tracked["entities"].append(eid)
            cur.execute(
                """
                INSERT INTO entity_aliases (entity_id, alias)
                VALUES (%s, %s)
                RETURNING id
                """,
                (eid, f"{marker}-Foo"),
            )
            local_id = cur.fetchone()[0]
            tracked["entity_aliases"].append(local_id)
            cur.execute("SELECT COALESCE(MAX(id), 0) + 91000 FROM entity_aliases")
            remote_id = cur.fetchone()[0]
        conn.commit()
        tracked["entity_aliases"].append(remote_id)

        result = ss.apply_rows(
            conn,
            "entity_aliases",
            [
                {
                    "id": str(remote_id),
                    "entity_id": str(eid),
                    "alias": f"{marker}-foo",
                }
            ],
            state,
        )
        conn.commit()
        assert result["applied"] == 0
        assert result["skipped"] == 1
        assert state["map"]["entity_aliases"][str(remote_id)] == str(local_id)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM entity_aliases WHERE id = %s", (remote_id,)
            )
            assert cur.fetchone()[0] == 0
            cur.execute(
                "SELECT COUNT(*) FROM entity_aliases WHERE lower(alias) = lower(%s)",
                (f"{marker}-Foo",),
            )
            assert cur.fetchone()[0] == 1


@requires_db
def test_procedures_steps_collision_maps_to_existing_row(sync_env):
    """Regression: two independently-mined procedures rows with identical
    ``steps`` but different ids (a real live incident — 21 such collisions
    stalled the procedures watermark on every sync) must map to the existing
    row instead of permanently failing."""
    marker, tracked, _ = sync_env
    steps_json = f'["run_shell", "{marker}-tool(action)"]'
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO procedures (steps, support_count) VALUES (%s, 3) RETURNING id",
                (steps_json,),
            )
            local_id = cur.fetchone()[0]
            tracked["procedures"].append(local_id)
            cur.execute("SELECT COALESCE(MAX(id), 0) + 93000 FROM procedures")
            remote_id = cur.fetchone()[0]
        conn.commit()
        tracked["procedures"].append(remote_id)

        state = ss.empty_state()
        result = ss.apply_rows(
            conn,
            "procedures",
            [{"id": str(remote_id), "steps": steps_json, "support_count": 5}],
            state,
        )
        conn.commit()

        assert result["applied"] == 0
        assert result["failed"] == 0
        assert result["skipped"] == 1
        assert state["map"]["procedures"][str(remote_id)] == str(local_id)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM procedures WHERE id = %s", (remote_id,))
            assert cur.fetchone()[0] == 0
            cur.execute(
                "SELECT COUNT(*) FROM procedures WHERE steps = %s", (steps_json,)
            )
            assert cur.fetchone()[0] == 1


@requires_db
def test_failing_alias_row_first_does_not_block_later_rows(sync_env):
    """Conflicting row first in a batch must not prevent later valid rows."""
    marker, tracked, _ = sync_env
    state = ss.empty_state()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO entities (name, type, summary)
                VALUES (%s, 'project', 'sync-test'), (%s, 'project', 'sync-test')
                RETURNING id
                """,
                (f"{marker}-first-a", f"{marker}-first-b"),
            )
            eid_a, eid_b = [r[0] for r in cur.fetchall()]
            tracked["entities"].extend([eid_a, eid_b])
            cur.execute(
                """
                INSERT INTO entity_aliases (entity_id, alias)
                VALUES (%s, %s)
                RETURNING id
                """,
                (eid_a, f"{marker}-Taken"),
            )
            local_id = cur.fetchone()[0]
            tracked["entity_aliases"].append(local_id)
            cur.execute("SELECT COALESCE(MAX(id), 0) + 92000 FROM entity_aliases")
            bad_id = cur.fetchone()[0]
            cur.execute("SELECT COALESCE(MAX(id), 0) + 92001 FROM entity_aliases")
            good_id = cur.fetchone()[0]
        conn.commit()
        tracked["entity_aliases"].extend([bad_id, good_id])

        # Conflict FIRST, valid row AFTER — classic aborted-tx poison shape.
        result = ss.apply_rows(
            conn,
            "entity_aliases",
            [
                {
                    "id": str(bad_id),
                    "entity_id": str(eid_a),
                    "alias": f"{marker}-taken",
                },
                {
                    "id": str(good_id),
                    "entity_id": str(eid_b),
                    "alias": f"{marker}-fresh-ok",
                },
            ],
            state,
        )
        conn.commit()
        assert state["map"]["entity_aliases"][str(bad_id)] == str(local_id)
        assert state["map"]["entity_aliases"][str(good_id)] == str(good_id)
        assert result["applied"] == 1
        with conn.cursor() as cur:
            cur.execute(
                "SELECT alias FROM entity_aliases WHERE id = %s", (good_id,)
            )
            assert cur.fetchone()[0] == f"{marker}-fresh-ok"


def test_lock_returns_deferred_when_held(monkeypatch, tmp_path):
    monkeypatch.setenv("AANYA_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("AANYA_SERVER_URL", "https://example.invalid")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    # Hold the lock as if another sync is running.
    assert ss._sync_lock.acquire(blocking=False)
    try:
        result = ss.run_sync("pull")
        assert result.get("deferred") is True
    finally:
        ss._sync_lock.release()


def test_maybe_sync_respects_aanya_sync_off(monkeypatch):
    monkeypatch.setenv("AANYA_SYNC", "0")
    monkeypatch.setenv("AANYA_SERVER_URL", "https://example.invalid")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")
    # Must not raise even with a bogus URL.
    ss.maybe_sync("pull")


def test_cli_main_help(capsys):
    with pytest.raises(SystemExit) as ei:
        ss.main(["--help"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "--pull" in out
    assert "--push" in out


@requires_db
def test_run_sync_does_not_advance_push_watermark_on_partial_server_apply(
    monkeypatch, sync_env
):
    """Regression: a 200/ok response with a partial per-table apply count must
    NOT advance that table's pushed watermark — else a real server-side
    failure (a stale schema, a broken FK, anything apply_push swallows via
    its per-row savepoints) permanently strands the unsent rows, since a
    later sync's ``WHERE ts > watermark`` would skip right past them.

    This is exactly the incident that motivated the fix: exchanges.trace
    was missing on the server, every exchange insert failed, and the old
    code advanced the watermark anyway because it only checked "ok", not
    the real per-table applied count.
    """
    marker, tracked, state_path = sync_env
    cid = f"{marker}-partial"
    tracked["conversations"].append(cid)
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conversations (id, title, source, created_at, updated_at) "
                "VALUES (%s, %s, 'tui', %s, %s)",
                (cid, f"{marker} partial", now, now),
            )
        conn.commit()

    monkeypatch.setenv("AANYA_SERVER_URL", "https://example.invalid")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "ok": True,
                # Server reports it applied/skipped NOTHING for this table —
                # simulating every row failing server-side (e.g. a missing
                # column) while the HTTP round trip itself still succeeded.
                "applied": {"conversations": {"applied": 0, "skipped": 0}},
                "pull": {},
                "server_max_ts": {},
                "server_state": {"map": {}},
            }

    import requests

    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResp())

    state = ss.empty_state()
    ss.save_state(state, state_path)

    with _conn() as conn:
        result = ss.run_sync("push", state_file=state_path, conn=conn)

    assert result["ok"] is True
    saved = ss.load_state(state_path)
    assert saved["watermarks"]["pushed"].get("conversations") is None, (
        "watermark must not advance when the server didn't actually apply the row"
    )


@requires_db
def test_run_sync_advances_push_watermark_when_server_fully_processes(
    monkeypatch, sync_env
):
    """Mirror of the above: a table where the server reports every sent row
    as applied (or legitimately skipped) DOES get its watermark advanced."""
    marker, tracked, state_path = sync_env
    cid = f"{marker}-full"
    tracked["conversations"].append(cid)
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conversations (id, title, source, created_at, updated_at) "
                "VALUES (%s, %s, 'tui', %s, %s)",
                (cid, f"{marker} full", now, now),
            )
        conn.commit()

    monkeypatch.setenv("AANYA_SERVER_URL", "https://example.invalid")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    def fake_post(url, json=None, **kwargs):
        # Report every pushed conversations row as applied — regardless of
        # how many real conversations already exist locally in this shared
        # dev DB — so the test's watermark assertion is robust to that count.
        sent = len((json or {}).get("push", {}).get("conversations") or [])

        class FakeResp:
            status_code = 200

            def json(self):
                return {
                    "ok": True,
                    "applied": {"conversations": {"applied": sent, "skipped": 0}},
                    "pull": {},
                    "server_max_ts": {},
                    "server_state": {"map": {}},
                }

        return FakeResp()

    import requests

    monkeypatch.setattr(requests, "post", fake_post)

    state = ss.empty_state()
    ss.save_state(state, state_path)

    with _conn() as conn:
        result = ss.run_sync("push", state_file=state_path, conn=conn)

    assert result["ok"] is True
    saved = ss.load_state(state_path)
    assert saved["watermarks"]["pushed"].get("conversations") is not None


@requires_db
def test_run_sync_does_not_advance_received_watermark_on_partial_local_apply(
    monkeypatch, sync_env
):
    """Pull-side mirror: a table where the LOCAL apply_push (of pulled rows)
    reports fewer processed rows than were pulled must not advance the
    received watermark — otherwise a local-side failure (e.g. a broken FK
    on this Mac) would permanently skip re-pulling that row too."""
    marker, tracked, state_path = sync_env
    now = datetime.now(timezone.utc).isoformat()

    monkeypatch.setenv("AANYA_SERVER_URL", "https://example.invalid")
    monkeypatch.setenv("AANYA_API_TOKEN", "tok")

    # A pulled memory_entities row referencing a memory_id that does not
    # exist locally — a guaranteed FK failure, so apply_push's local
    # apply_rows call will report 0 applied/skipped for this table.
    bogus_row = {"memory_id": "999999999", "entity_id": "999999999"}

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "ok": True,
                "applied": {},
                "pull": {"memory_entities": [bogus_row]},
                "server_max_ts": {"memory_entities": now},
                "server_state": {"map": {}},
            }

    import requests

    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResp())

    state = ss.empty_state()
    ss.save_state(state, state_path)

    with _conn() as conn:
        result = ss.run_sync("pull", state_file=state_path, conn=conn)

    assert result["ok"] is True
    saved = ss.load_state(state_path)
    assert saved["watermarks"]["received"].get("memory_entities") is None


# --------------------------------------------------------------------------
# entities_name_lower_idx collision (2026-08-26 incident)
# --------------------------------------------------------------------------


@requires_db
def test_entities_name_lower_collision_does_not_abort_batch_and_remaps_dependents(
    sync_env,
):
    """Regression: two sides independently create an entity with the same
    name (e.g. "hud") under different ids. Live failure: the remote id was
    left unmapped forever ("unique skip entities id=920: ..."), so every
    dependent row in the SAME batch referencing it (memory_entities) then
    failed its own FK check ("Key (entity_id)=(920) is not present"), and
    the whole batch permanently failed to advance its watermark on every
    subsequent sync run.
    """
    marker, tracked, _ = sync_env
    state = ss.empty_state()
    with _conn() as conn:
        with conn.cursor() as cur:
            # Local entity that will collide by name (case-insensitively).
            cur.execute(
                "INSERT INTO entities (name, type, summary) VALUES (%s, 'project', 'sync-test') RETURNING id",
                (f"{marker}-Hud",),
            )
            local_entity_id = cur.fetchone()[0]
            tracked["entities"].append(local_entity_id)

            # A real local memory row to attach the (remapped) entity to.
            cur.execute(
                "INSERT INTO memories (type, content, embedding) VALUES (%s, %s, %s) RETURNING id",
                ("fact", f"{marker} memory", [0.0] * 8),
            )
            local_memory_id = cur.fetchone()[0]
            tracked["memories"].append(local_memory_id)

            cur.execute("SELECT COALESCE(MAX(id), 0) + 90000 FROM entities")
            remote_entity_id = cur.fetchone()[0]
        conn.commit()
        tracked["entities"].append(remote_entity_id)

        push = {
            "entities": [
                {
                    "id": str(remote_entity_id),
                    "name": f"{marker}-hud",  # lower() collides with local
                    "type": "project",
                    "summary": "sync-test remote",
                }
            ],
            "memory_entities": [
                {
                    "memory_id": str(local_memory_id),
                    "entity_id": str(remote_entity_id),
                }
            ],
        }
        result = ss.apply_push(conn, push, state, tables=ss.TABLES)
        conn.commit()

        # The colliding entity must map to the EXISTING local row, not fail.
        assert state["map"]["entities"][str(remote_entity_id)] == str(local_entity_id)
        assert result["entities"]["failed"] == 0

        # The dependent memory_entities row must land under the REMAPPED
        # local entity id — not fail with a dangling FK, and not be
        # attempted against the nonexistent remote id.
        assert result["memory_entities"]["failed"] == 0
        assert result["memory_entities"]["applied"] >= 1
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM memory_entities WHERE memory_id = %s AND entity_id = %s",
                (local_memory_id, local_entity_id),
            )
            assert cur.fetchone()[0] == 1
            cur.execute(
                "SELECT COUNT(*) FROM memory_entities WHERE entity_id = %s",
                (remote_entity_id,),
            )
            assert cur.fetchone()[0] == 0
            # Transaction still usable after the conflict.
            cur.execute("SELECT 1")
            assert cur.fetchone()[0] == 1

    # Cleanup of the memory_entities join row happens via ON DELETE CASCADE
    # when the tracked entity/memory rows are deleted in fixture teardown.


@requires_db
def test_stale_composite_ref_mapping_self_heals_instead_of_reclobbering(sync_env):
    """Regression: a composite-pk reference row (memory_entities.entity_id ->
    entities) whose OWN mapping was cached BEFORE the referenced entity got
    remapped (e.g. renamed and merged into an existing "hud" entity — the
    exact scenario the collision fallback above handles) kept re-inserting
    with the STALE, no-longer-valid entity id FOREVER, even after the
    entities-level mapping had already been corrected — because the
    "known mapping" branch trusted a cached composite key over the row's own
    freshly remapped reference columns. Live failure, reproduced exactly:
    memory_entities id=1000949:948 kept failing its FK check on every single
    retry with the identical error, never advancing, even with the entities
    collision itself already fixed and persisted.
    """
    marker, tracked, _ = sync_env
    state = ss.empty_state()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO entities (name, type, summary) VALUES (%s, 'project', 'sync-test') RETURNING id",
                (f"{marker}-hud",),
            )
            local_entity_id = cur.fetchone()[0]
            tracked["entities"].append(local_entity_id)
            cur.execute(
                "INSERT INTO memories (type, content, embedding) VALUES (%s, %s, %s) RETURNING id",
                ("fact", f"{marker} memory", [0.0] * 8),
            )
            local_memory_id = cur.fetchone()[0]
            tracked["memories"].append(local_memory_id)
            cur.execute("SELECT COALESCE(MAX(id), 0) + 91000 FROM entities")
            remote_entity_id = cur.fetchone()[0]
        conn.commit()
        tracked["entities"].append(remote_entity_id)

        # entities-level remap already resolved+persisted (simulates the
        # collision fallback having already run in an EARLIER sync).
        state.setdefault("map", {}).setdefault("entities", {})[
            str(remote_entity_id)
        ] = str(local_entity_id)
        # ...but the DEPENDENT memory_entities row's own composite mapping
        # is STALE — cached back when entity_id was still self-mapped, i.e.
        # before it was ever remapped. This is the exact shape found on the
        # live server's persisted sync_state.json.
        raw_key = f"{local_memory_id}:{remote_entity_id}"
        state.setdefault("map", {}).setdefault("memory_entities", {})[
            raw_key
        ] = raw_key

        push = {
            "memory_entities": [
                {"memory_id": str(local_memory_id), "entity_id": str(remote_entity_id)}
            ],
        }
        result = ss.apply_push(conn, push, state, tables=ss.TABLES)
        conn.commit()

        assert result["memory_entities"]["failed"] == 0
        assert result["memory_entities"]["applied"] == 1
        # The row must land under the CURRENT (remapped) local entity id.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM memory_entities WHERE memory_id = %s AND entity_id = %s",
                (local_memory_id, local_entity_id),
            )
            assert cur.fetchone()[0] == 1

        # The cache itself must self-heal — no longer point at the stale id —
        # so this correction doesn't have to be redone on every future sync.
        assert state["map"]["memory_entities"][raw_key] == f"{local_memory_id}:{local_entity_id}"

        # A second apply with the now-healed cache is a clean idempotent
        # no-op, not a repeat failure.
        result2 = ss.apply_push(conn, push, state, tables=ss.TABLES)
        conn.commit()
        assert result2["memory_entities"] == {"applied": 0, "skipped": 1, "failed": 0}


# --------------------------------------------------------------------------
# schema drift (2026-08-26 incident: conversations.title_source missing
# locally because nothing but conversations.py's own _connect() ever
# applied its migration, and a standalone `aanya sync` never called that)
# --------------------------------------------------------------------------


def test_ensure_owning_schemas_calls_each_owning_module(monkeypatch):
    calls = []

    class _Fake:
        def __init__(self, name):
            self.__name__ = name

        def _ensure_schema(self, conn):
            calls.append((self.__name__, conn))

    fake_conversations = _Fake("orchestrator.conversations")
    fake_memory_store = _Fake("orchestrator.memory.store")
    fake_workflows_store = _Fake("orchestrator.workflows.store")

    monkeypatch.setattr(ss, "_connect", ss._connect)  # sanity: not shadowed
    import orchestrator.conversations as real_conversations
    import orchestrator.memory.store as real_memory_store
    import orchestrator.workflows.store as real_workflows_store

    monkeypatch.setattr(real_conversations, "_ensure_schema", fake_conversations._ensure_schema)
    monkeypatch.setattr(real_memory_store, "_ensure_schema", fake_memory_store._ensure_schema)
    monkeypatch.setattr(real_workflows_store, "_ensure_schema", fake_workflows_store._ensure_schema)

    sentinel_conn = object()
    ss._ensure_owning_schemas(sentinel_conn)

    called_names = {name for name, _ in calls}
    assert called_names == {
        "orchestrator.conversations",
        "orchestrator.memory.store",
        "orchestrator.workflows.store",
    }
    assert all(conn is sentinel_conn for _, conn in calls)


def test_ensure_owning_schemas_is_best_effort_across_module_failures(monkeypatch):
    """One module's migration failing must not block the others (or raise) —
    same best-effort contract as every other DB helper in this project."""
    import orchestrator.conversations as real_conversations
    import orchestrator.memory.store as real_memory_store
    import orchestrator.workflows.store as real_workflows_store

    calls = []
    monkeypatch.setattr(
        real_conversations,
        "_ensure_schema",
        lambda conn: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(
        real_memory_store, "_ensure_schema", lambda conn: calls.append("memory")
    )
    monkeypatch.setattr(
        real_workflows_store, "_ensure_schema", lambda conn: calls.append("workflows")
    )

    ss._ensure_owning_schemas(object())  # must not raise

    assert calls == ["memory", "workflows"]


@requires_db
def test_connect_in_a_fresh_process_ensures_conversations_schema():
    """Integration proof for the real incident, without ever touching the
    live table's actual columns (this DB is shared with real processes —
    dropping a column, even briefly, is not a safe way to test this).

    A brand-new Python process has every module's `_schema_ready` flag at
    its default False, exactly like a genuinely fresh `aanya sync` run — so
    spawning one and calling state_sync._connect() there is a faithful,
    non-destructive stand-in for "a process that never touched
    conversations.py directly". It must not error, and the column it would
    have needed to migrate must exist afterward.
    """
    import subprocess
    import sys

    script = (
        "from orchestrator import state_sync as ss\n"
        "conn = ss._connect()\n"
        "assert conn is not None, 'connect failed'\n"
        "with conn.cursor() as cur:\n"
        "    cur.execute(\n"
        "        \"SELECT column_name FROM information_schema.columns \"\n"
        "        \"WHERE table_name = 'conversations' AND column_name = 'title_source'\"\n"
        "    )\n"
        "    row = cur.fetchone()\n"
        "assert row is not None, 'title_source column missing after _connect()'\n"
        "conn.close()\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout
