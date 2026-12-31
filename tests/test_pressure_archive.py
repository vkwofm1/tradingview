import gzip
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys
import uuid

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
pressure = importlib.import_module("pressure_archive")
worker = importlib.import_module("pressure_archive_source")


def space(free=180, ratio=0.53):
    return {"free": free * pressure.GIB, "total": 400 * pressure.GIB, "used_ratio": ratio}


@pytest.mark.parametrize("free,ratio,expected", [(61, .84, False), (60, .5, True), (100, .85, True)])
def test_pressure_is_capacity_only(free, ratio, expected):
    assert pressure.pressured(space(free, ratio)) is expected


@pytest.mark.parametrize("free,ratio,expected", [(80, .8, True), (79, .7, False), (81, .81, False)])
def test_recovery_hysteresis(free, ratio, expected):
    assert pressure.recovered(space(free, ratio)) is expected


@pytest.mark.parametrize("execute", [False, True])
def test_healthy_capacity_only_reads_size_metadata_never_data_or_d(monkeypatch, tmp_path, execute):
    monkeypatch.setattr(pressure, "STATE", tmp_path)
    monkeypatch.setattr(pressure, "disk_state", lambda *_: space())
    def inspect(request):
        assert request == {"action": "inspect"}
        return {"source": {}, "table_bytes": {t: pressure.GIB for t in pressure.TABLES}}
    monkeypatch.setattr(pressure, "source", inspect)
    monkeypatch.setattr(pressure, "initialize_sink", lambda *_: pytest.fail("must not contact D"))
    assert pressure.run(execute=execute) == 0
    assert (tmp_path / "pressure-status.json").exists() is execute


def test_dry_run_under_pressure_has_no_mutations(monkeypatch, tmp_path):
    monkeypatch.setattr(pressure, "STATE", tmp_path)
    monkeypatch.setattr(pressure, "disk_state", lambda *_: space(50, .9))
    def inspect(request):
        assert request == {"action": "inspect"}
        return {"source": {}, "table_bytes": {t: pressure.GIB for t in pressure.TABLES}}
    monkeypatch.setattr(pressure, "source", inspect)
    assert pressure.run(execute=False) == 0
    assert list(tmp_path.iterdir()) == []


def test_latched_interruption_does_not_drain_more_history(monkeypatch, tmp_path):
    (tmp_path / "pressure-status.json").write_text('{"requires_attention":true}')
    monkeypatch.setattr(pressure, "STATE", tmp_path)
    monkeypatch.setattr(pressure, "disk_state", lambda *_: space(50, .9))
    monkeypatch.setattr(pressure, "source", lambda *_: pytest.fail("must not resume automatically"))
    assert pressure.run(execute=True) == 1


@pytest.mark.parametrize("table", ["market_candles", "market_data"])
def test_selection_and_deletion_preserve_recent_and_latest_rows(table):
    selection, deletion = worker.select_sql(table), worker.delete_sql(table)
    for query in (selection, deletion):
        assert "interval '90 days'" in query
        assert "finished_at IS NOT NULL" in query
        assert "OFFSET 1999" in query if table == "market_candles" else "OFFSET 19" in query
    assert "to_jsonb(t)=r" in deletion
    assert "RETURNING t.id" in deletion
    assert "'1d'" not in selection


def test_worker_rejects_arbitrary_table():
    with pytest.raises(ValueError):
        worker.delete_sql("jobs; DROP DATABASE tradingview")


def test_psycopg2_adapter_commits_and_restores_autocommit():
    events = []

    class RawConnection:
        autocommit = None

        def cursor(self):
            return self

        def execute(self, query, params=None):
            events.append((query, params))
            return self

        def commit(self):
            events.append("commit")

        def rollback(self):
            events.append("rollback")

        def close(self):
            events.append("close")

    raw = RawConnection()
    with worker.Psycopg2Connection(raw) as connection:
        assert raw.autocommit is True
        with connection.transaction():
            assert raw.autocommit is False
            connection.execute("SELECT %s", (1,))
        assert raw.autocommit is True
    assert events == [("SELECT %s", (1,)), "commit", "close"]


def test_psycopg2_adapter_rolls_back_and_restores_autocommit():
    events = []

    class RawConnection:
        autocommit = None

        def rollback(self):
            events.append("rollback")

        def close(self):
            events.append("close")

    raw = RawConnection()
    with pytest.raises(RuntimeError, match="stop"):
        with worker.Psycopg2Connection(raw) as connection:
            with connection.transaction():
                raise RuntimeError("stop")
    assert raw.autocommit is True
    assert events == ["rollback", "close"]


def test_prepare_timeout_retries_once_with_bounded_smaller_batch(monkeypatch):
    calls = []

    def source(request):
        calls.append(request)
        if len(calls) == 1:
            raise RuntimeError("source prepare failed: QueryCanceled SQLSTATE=57014")
        return {"rows": [], "jobs": []}

    monkeypatch.setattr(pressure, "source", source)
    assert pressure.prepare_batch({"system_id": "1"}, "market_candles") == {
        "rows": [],
        "jobs": [],
    }
    assert "limit" not in calls[0]
    assert calls[1]["limit"] == pressure.PREPARE_FALLBACK_LIMIT


def test_prepare_non_timeout_failure_is_not_retried(monkeypatch):
    calls = []

    def source(request):
        calls.append(request)
        raise RuntimeError("source prepare failed: OperationalError SQLSTATE=08006")

    monkeypatch.setattr(pressure, "source", source)
    with pytest.raises(RuntimeError, match="08006"):
        pressure.prepare_batch({"system_id": "1"}, "market_candles")
    assert len(calls) == 1


def test_reclaim_targets_postgres_pod_not_restartable_app(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if "VACUUM (FULL, ANALYZE) market_candles" in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        size = 20 if len(calls) > 2 else 30
        value = {"system_id": "1", "database": "db", "table_bytes": size, "last_analyze": None}
        return subprocess.CompletedProcess(command, 0, json.dumps(value), "")

    import subprocess

    monkeypatch.setattr(pressure.subprocess, "run", run)
    result = pressure.reclaim_source({
        "action": "reclaim", "table": "market_candles",
        "expected_source": {"system_id": "1", "database": "db"}, "max_table_bytes": 40,
    })
    assert result["relation_reclaimed_bytes"] == 10
    assert all("statefulset/tradingview-postgres" in call for call in calls)
    assert all("deployment/tradingview" not in call for call in calls)


def test_large_table_triggers_before_rewrite_headroom_is_lost():
    assert not pressure.pressured(space(130, .6))
    assert pressure.pressured(space(130, .6), rewrite_reserve=120 * pressure.GIB)
    assert not pressure.recovered(space(150, .6), rewrite_reserve=120 * pressure.GIB)


def test_rewrite_reserve_checked_before_d(monkeypatch):
    monkeypatch.setattr(pressure, "disk_state", lambda *_: space(25, .95))
    monkeypatch.setattr(pressure.archive, "require_archive_volume", lambda: pytest.fail("already unsafe"))
    with pytest.raises(RuntimeError, match="rewrite reserve"):
        pressure.require_reserves(10 * pressure.GIB)


def test_d_missing_prevents_cleanup(monkeypatch):
    monkeypatch.setattr(pressure, "disk_state", lambda *_: space())
    def missing():
        raise RuntimeError("D missing")
    monkeypatch.setattr(pressure.archive, "require_archive_volume", missing)
    with pytest.raises(RuntimeError, match="D missing"):
        pressure.require_reserves(pressure.GIB)


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    events = []
    current = space(55, .87)
    calls = 0
    batch = {"source": {"database": "test"}, "table": "market_candles",
             "rows": [{"id": 1}], "jobs": []}
    monkeypatch.setattr(pressure, "STATE", tmp_path)
    monkeypatch.setattr(pressure, "disk_state", lambda *_: dict(current))
    monkeypatch.setattr(pressure, "require_backing_filesystem", lambda *_: None)
    monkeypatch.setattr(pressure, "require_reserves", lambda *_: None)
    monkeypatch.setattr(pressure, "initialize_sink", lambda *_: events.append("sink_checked"))
    def persist(_):
        events.append("durable_file_and_db_readback_verified")
        return "pressure_test", "a" * 64
    monkeypatch.setattr(pressure, "persist_and_verify", persist)
    def source(request):
        nonlocal calls
        action = request["action"]
        events.append(action)
        if action == "inspect":
            return {"source": batch["source"], "table_bytes": {t: pressure.GIB for t in pressure.TABLES}}
        if action == "prepare":
            calls += 1
            return batch if calls == 1 else {**batch, "rows": []}
        if action == "delete":
            state = json.loads((tmp_path / "pressure-status.json").read_text())
            assert state["requires_attention"] and state["state"] == "deletion_pending"
            assert "durable_file_and_db_readback_verified" in events
            return {"deleted_ids": [1], "skipped_changed_or_protected": 0}
        if action == "reclaim":
            current.update(space(90, .75))
            return {"relation_reclaimed_bytes": pressure.GIB}
        raise AssertionError(action)
    monkeypatch.setattr(pressure, "source", source)
    return events, source


def test_end_to_end_order_and_physical_recovery(pipeline, tmp_path):
    events, _ = pipeline
    assert pressure.run(execute=True) == 0
    assert events.index("durable_file_and_db_readback_verified") < events.index("delete") < events.index("reclaim")
    state = json.loads((tmp_path / "pressure-status.json").read_text())
    assert state["state"] == "recovered" and state["source_deleted_rows"] == 1
    assert not state.get("requires_attention")


def test_failed_verification_never_deletes(pipeline, monkeypatch):
    events, _ = pipeline
    def mismatch(_):
        raise RuntimeError("archive committed readback mismatch")
    monkeypatch.setattr(pressure, "persist_and_verify", mismatch)
    with pytest.raises(RuntimeError, match="readback mismatch"):
        pressure.run(execute=True)
    assert "delete" not in events


def test_reclaim_timeout_latches_and_stops(pipeline, monkeypatch, tmp_path):
    events, original = pipeline
    def source(request):
        if request["action"] == "reclaim":
            raise RuntimeError("QueryCanceled SQLSTATE=57014")
        return original(request)
    monkeypatch.setattr(pressure, "source", source)
    with pytest.raises(RuntimeError, match="57014"):
        pressure.run(execute=True)
    assert json.loads((tmp_path / "pressure-status.json").read_text())["requires_attention"]
    assert events.count("delete") == 1
    assert pressure.run(execute=True) == 1


def test_reclaim_timeout_resumes_only_verified_batch(pipeline, monkeypatch, tmp_path):
    events, original = pipeline

    def timeout(request):
        if request["action"] == "reclaim":
            raise RuntimeError("source reclaim failed: QueryCanceled SQLSTATE=57014")
        return original(request)

    monkeypatch.setattr(pressure, "source", timeout)
    with pytest.raises(RuntimeError, match="57014"):
        pressure.run(execute=True)
    monkeypatch.setattr(pressure, "source", original)
    monkeypatch.setattr(pressure, "require_archived_batch", lambda value: events.append("archive_reverified"))
    monkeypatch.setattr(pressure, "require_reclaim_reserve", lambda *_: None)
    monkeypatch.setattr(pressure, "postgres_relation", lambda *_: {"table_bytes": pressure.GIB})

    assert pressure.run(execute=True, retry=True) == 0
    assert events.count("delete") == 1
    assert events[-2:] == ["archive_reverified", "reclaim"]
    state = json.loads((tmp_path / "pressure-status.json").read_text())
    assert state["state"] == "recovered" and not state.get("requires_attention")


def test_archive_sql_failure_retries_verified_batch_before_new_deletion(
    pipeline, monkeypatch, tmp_path
):
    events, original = pipeline
    (tmp_path / "pressure-status.json").write_text(
        json.dumps(
            {
                "state": "failed",
                "requires_attention": True,
                "reason": "archive SQL failed: transient interop",
                "batch_id": "pressure_test",
                "sha256": "a" * 64,
                "table": "market_candles",
                "updated_at": "2026-10-19T00:00:00+00:00",
            }
        )
    )
    monkeypatch.setattr(pressure, "require_archived_batch", lambda value: events.append("archive_reverified"))
    monkeypatch.setattr(pressure, "require_reclaim_reserve", lambda *_: None)
    monkeypatch.setattr(pressure, "postgres_relation", lambda *_: {"table_bytes": pressure.GIB})

    assert pressure.run(execute=True, retry=True) == 0
    assert "prepare" not in events and "delete" not in events
    assert events[-2:] == ["archive_reverified", "reclaim"]


def test_source_correction_stops_further_cleanup(pipeline, monkeypatch):
    events, original = pipeline
    def source(request):
        if request["action"] == "delete":
            return {"deleted_ids": [], "skipped_changed_or_protected": 1}
        return original(request)
    monkeypatch.setattr(pressure, "source", source)
    with pytest.raises(RuntimeError, match="changed or became protected"):
        pressure.run(execute=True)
    assert "reclaim" not in events


def test_verified_partial_progress_continues_on_next_tick(pipeline, monkeypatch, tmp_path):
    _, original = pipeline
    free = 55
    monkeypatch.setattr(pressure, "disk_state", lambda *_: space(free, .87))
    def source(request):
        nonlocal free
        if request["action"] == "reclaim":
            free += 1
            return {"relation_reclaimed_bytes": pressure.GIB}
        return original(request)
    monkeypatch.setattr(pressure, "source", source)
    assert pressure.run(execute=True) == 0
    state = json.loads((tmp_path / "pressure-status.json").read_text())
    assert state["state"] == "partial" and state["pressure_active"]
    assert not state.get("requires_attention")


def test_next_table_probe_failure_preserves_completed_reclaim(pipeline, monkeypatch, tmp_path):
    _, original = pipeline
    monkeypatch.setattr(pressure, "disk_state", lambda *_: space(55, .87))
    def source(request):
        if request["action"] == "prepare" and request["table"] == "market_data":
            raise RuntimeError("source prepare failed: transport")
        return original(request)
    monkeypatch.setattr(pressure, "source", source)
    with pytest.raises(RuntimeError, match="prepare failed"):
        pressure.run(execute=True)
    state = json.loads((tmp_path / "pressure-status.json").read_text())
    assert state["state"] == "partial"
    assert state["reclaimed_table"] == "market_candles"
    assert state["source_deleted_rows"] == 1
    assert not state.get("requires_attention")


def test_relation_shrink_is_not_failed_when_concurrent_writes_reduce_disk_free(
    pipeline, monkeypatch, tmp_path
):
    _, original = pipeline
    states = iter((space(55, .87), space(54, .88)))
    latest = space(54, .88)

    def disk(*_):
        nonlocal latest
        try:
            latest = next(states)
        except StopIteration:
            pass
        return dict(latest)

    def source(request):
        if request["action"] == "reclaim":
            return {"relation_reclaimed_bytes": pressure.GIB}
        return original(request)

    monkeypatch.setattr(pressure, "disk_state", disk)
    monkeypatch.setattr(pressure, "source", source)
    assert pressure.run(execute=True) == 0
    state = json.loads((tmp_path / "pressure-status.json").read_text())
    assert state["state"] == "partial" and state["pressure_active"]
    assert not state.get("requires_attention")


def test_no_eligible_history_stops_instead_of_relaxing_protection(pipeline, monkeypatch, tmp_path):
    events, original = pipeline
    def source(request):
        if request["action"] == "prepare":
            return {"rows": []}
        return original(request)
    monkeypatch.setattr(pressure, "source", source)
    assert pressure.run(execute=True) == 1
    assert "delete" not in events and "reclaim" not in events
    assert json.loads((tmp_path / "pressure-status.json").read_text())["requires_attention"]


def test_transient_failure_before_deletion_can_retry_next_tick(pipeline, monkeypatch, tmp_path):
    def unavailable(_):
        raise RuntimeError("D disconnected before deletion")
    monkeypatch.setattr(pressure, "initialize_sink", unavailable)
    (tmp_path / "pressure-status.json").write_text(json.dumps({"disk": {"free": -1}}))
    monkeypatch.setattr(sys, "argv", ["pressure_archive.py", "--run"])
    assert pressure.main() == 1
    state = json.loads((tmp_path / "pressure-status.json").read_text())
    assert state["state"] == "retry_wait" and not state["requires_attention"]
    assert state["disk"] == pressure.disk_state()


def test_manifest_file_and_committed_readback(monkeypatch, tmp_path):
    (tmp_path / "backups").mkdir()
    monkeypatch.setattr(pressure.archive, "ROOT", tmp_path)
    batch = {"source": {"system_id": "1"}, "table": "market_data",
             "rows": [{"id": 1, "payload": "한글 ' \\"}], "jobs": []}
    calls = []
    def psql(query, database, user="archive_owner"):
        calls.append((query, user))
        if "jsonb_agg(to_jsonb(r)" in query:
            return json.dumps(batch["rows"])
        return json.dumps(batch) if user == "archive_reader" else ""
    monkeypatch.setattr(pressure.archive, "psql", psql)
    batch_id, digest = pressure.persist_and_verify(batch)
    with gzip.open(tmp_path / "backups/pressure" / (batch_id + ".json.gz"), "rb") as data:
        assert hashlib.sha256(data.read()).hexdigest() == digest
    assert "INSERT INTO" in calls[0][0] and calls[1][1] == "archive_reader"


@pytest.mark.skipif(os.environ.get("WINDOWS_ARCHIVE_INTEGRATION") != "1", reason="Windows DB opt-in")
def test_native_selection_corrections_archive_readback_and_reclaim(monkeypatch):
    """Isolated database only; no production source rows are modified."""
    database = "pressure_verify_" + uuid.uuid4().hex[:8]
    archive = pressure.archive
    archive.psql(f'CREATE DATABASE "{database}" TEMPLATE template0;')
    owned_files = []
    try:
        monkeypatch.setattr(archive, "DATABASE", database)
        native_psql = archive.psql
        def isolated_psql(query, database="postgres", user="archive_owner"):
            # Production HBA deliberately limits reader logins to tradingview_archive.
            # Keep it intact: use the identical read-only role inside this isolated test DB.
            if user == "archive_reader":
                query = "SET ROLE archive_reader; SET default_transaction_read_only=on;\n" + query
                user = "archive_owner"
            return native_psql(query, database, user)
        monkeypatch.setattr(archive, "psql", isolated_psql)
        archive.psql("""CREATE TABLE jobs(id text PRIMARY KEY,collector text,status text,
          created_at timestamptz,finished_at timestamptz,result_count integer,error text);
          CREATE TABLE market_data(id integer PRIMARY KEY,job_id text REFERENCES jobs,
          collector text,symbol text,payload text,collected_at timestamptz);
          CREATE TABLE market_candles(id integer PRIMARY KEY,job_id text REFERENCES jobs,
          collector text,symbol text,interval text,candle_time timestamptz,payload text,collected_at timestamptz);
          INSERT INTO jobs VALUES('j','test','completed',now()-interval '200 days',now()-interval '199 days',0,NULL);
          INSERT INTO market_data SELECT i,'j','test','OLD', '한국어 quoted '' '||i,
          now()-interval '200 days'+i*interval '1 minute' FROM generate_series(1,25)i;
          INSERT INTO market_candles SELECT i,'j','test','OLD','1m',
          now()-interval '200 days'+i*interval '1 minute','{}',now()-interval '100 days'
          FROM generate_series(1,2005)i;
          INSERT INTO market_candles VALUES(3000,'j','test','DAILY','1d',now()-interval '999 days','{}',now()-interval '998 days');
          GRANT CONNECT ON DATABASE """ + database + " TO archive_reader;", database)
        columns = json.loads(archive.psql("""SELECT json_agg(json_build_array(
          table_name,column_name,udt_name,is_nullable) ORDER BY table_name,ordinal_position)
          FROM information_schema.columns WHERE table_schema='public'
          AND table_name IN ('jobs','market_data','market_candles')""", database))
        expected = {"schema_sha256": hashlib.sha256(json.dumps(columns).encode()).hexdigest()}
        pressure.initialize_sink(expected)
        for table, remaining in (("market_data", 21), ("market_candles", 2002)):
            select = worker.select_sql(table).replace("%s", "20")
            rows = json.loads(archive.psql(f"SELECT json_agg(q.to_jsonb) FROM ({select}) q;", database))
            assert len(rows) == 5
            jobs = json.loads(archive.psql("SELECT json_agg(to_jsonb(j)) FROM jobs j;", database))
            batch = {"source": expected, "table": table, "rows": rows, "jobs": jobs}
            batch_id, _ = pressure.persist_and_verify(batch)
            owned_files.append(archive.ROOT / "backups/pressure" / (batch_id + ".json.gz"))
            assert int(archive.psql(f"SELECT count(*) FROM archive_meta.migrated_{table} WHERE batch_id='{batch_id}';",
                                    database, "archive_reader")) == 5
            # A source correction after archive verification must never be deleted.
            archive.psql(f"UPDATE {table} SET payload='corrected' WHERE id=1;", database)
            query = worker.delete_sql(table).replace("%s", archive.literal(json.dumps(rows)))
            assert len(archive.psql(query, database).splitlines()) == 4
            assert int(archive.psql(f"SELECT count(*) FROM {table};", database)) == remaining
            assert archive.psql(f"SELECT payload FROM {table} WHERE id=1;", database) == "corrected"
        # Verify actual physical shrinking, not only logical deletion/row counts.
        archive.psql("INSERT INTO market_data SELECT i,'j','test','BLOAT',repeat(md5(i::text),40),now() "
                     "FROM generate_series(10000,18000)i; DELETE FROM market_data WHERE id>=10000;", database)
        before = int(archive.psql("SELECT pg_total_relation_size('market_data');", database))
        archive.psql("SET lock_timeout='1s'; SET statement_timeout='30s'; VACUUM (FULL, ANALYZE) market_data;", database)
        after = int(archive.psql("SELECT pg_total_relation_size('market_data');", database))
        assert before > after
    finally:
        archive.psql(f'DROP DATABASE "{database}";')
        for path in owned_files:
            path.unlink()


def test_transport_retry_without_analyze_timestamp_reclaims_verified_batch(monkeypatch, tmp_path):
    monkeypatch.setattr(pressure, "STATE", tmp_path)
    calls = []
    monkeypatch.setattr(pressure, "require_archived_batch", lambda _: calls.append("verify"))
    monkeypatch.setattr(pressure, "postgres_relation", lambda _: {"table_bytes": 30, "last_analyze": None})
    monkeypatch.setattr(pressure, "require_reclaim_reserve", lambda _: None)
    monkeypatch.setattr(pressure, "disk_state", lambda: space())
    def source(request):
        assert request["action"] == "reclaim"
        calls.append("reclaim")
        return {"relation_reclaimed_bytes": 10, "table_after_bytes": 20}
    monkeypatch.setattr(pressure, "source", source)
    previous = {"table": "market_candles", "reason": "source reclaim failed: transport SQLSTATE=None",
                "updated_at": "2026-11-01T22:22:16+00:00", "batch_id": "verified", "sha256": "a" * 64}
    assert pressure.resume_reclaim(previous, {"table_bytes": {"market_candles": 30}, "source": {}}, 0) == 0
    assert calls == ["verify", "reclaim"]
    state = json.loads((tmp_path / "pressure-status.json").read_text())
    assert state["state"] == "recovered" and state["source_deleted_rows"] == 0


@pytest.mark.parametrize("message,code", [("canceling statement due to statement timeout", "57014"),
                                           ("canceling statement due to lock timeout", "55P03")])
def test_reclaim_failure_preserves_timeout_classification_without_raw_stderr(monkeypatch, message, code):
    import subprocess
    monkeypatch.setattr(pressure, "postgres_relation", lambda _: {"table_bytes": 30, "system_id": "1", "database": "db"})
    def run(command, **kwargs):
        assert kwargs["timeout"] > 30 * 60
        options = next(value for value in command if "statement_timeout=" in value)
        assert "statement_timeout=1800000" in options
        return subprocess.CompletedProcess(command, 1, "", "ERROR: " + message + " secret-value")
    monkeypatch.setattr(pressure.subprocess, "run", run)
    with pytest.raises(RuntimeError) as error:
        pressure.reclaim_source({"table": "market_candles", "expected_source": {"system_id": "1", "database": "db"}, "max_table_bytes": 40})
    assert code in str(error.value) and "secret-value" not in str(error.value)


def test_scan_cursor_is_scoped_to_source_and_advanced_atomically(monkeypatch, tmp_path):
    monkeypatch.setattr(pressure, "STATE", tmp_path)
    batch = {"source": {"system_id": "1"}, "table": "market_data", "next_after_id": 123}
    pressure.advance_scan(batch)
    calls = []
    monkeypatch.setattr(pressure, "source", lambda request: calls.append(request) or {})
    pressure.prepare_batch(batch["source"], batch["table"])
    pressure.prepare_batch({"system_id": "2"}, batch["table"])
    assert [call["after_id"] for call in calls] == [123, 0]


def test_empty_protected_page_advances_without_deletion(pipeline, monkeypatch, tmp_path):
    events, original = pipeline
    monkeypatch.setattr(pressure, "MAX_BATCHES", 1)
    def source(request):
        if request["action"] == "prepare":
            return {"source": {"database": "test"}, "table": request["table"],
                    "rows": [], "next_after_id": 2000, "scan_complete": False}
        return original(request)
    monkeypatch.setattr(pressure, "source", source)
    assert pressure.run(execute=True) == 0
    assert "delete" not in events
    assert json.loads((tmp_path / "scan-market_data.json").read_text())["after_id"] == 2000
    state = json.loads((tmp_path / "pressure-status.json").read_text())
    assert state["state"] == "partial" and not state.get("requires_attention")


def test_retry_never_bypasses_unverified_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(pressure, "STATE", tmp_path)
    monkeypatch.setattr(pressure, "disk_state", lambda: space())
    (tmp_path / "pressure-status.json").write_text(json.dumps({
        "requires_attention": True, "reason": "source rows changed or became protected"
    }))
    monkeypatch.setattr(pressure, "source", lambda _: pytest.fail("unsafe resume"))
    assert pressure.run(execute=True, retry=True) == 1


def test_worker_limits_candidates_before_retention_checks(monkeypatch):
    from contextlib import nullcontext
    calls = []
    class Conn:
        def transaction(self):
            return nullcontext()
        def execute(self, query, params=None):
            calls.append((query, params))
            if query.startswith("SELECT id FROM"):
                return [(101,), (105,)]
            return []
    monkeypatch.setattr(worker, "identity", lambda _: {"system_id": "1"})
    result = worker.dispatch(Conn(), {"action": "prepare", "table": "market_candles",
                                     "expected_source": {"system_id": "1"}, "after_id": 100, "limit": 500})
    candidate = next(c for c in calls if c[0].startswith("SELECT id FROM"))
    assert candidate[1] == (100, 500)
    check = next(c for c in calls if c[0].startswith("SELECT to_jsonb(t)"))
    assert "t.id=ANY(%s)" in check[0] and check[1] == ([101, 105],)
    assert result["next_after_id"] == 105 and not result["scan_complete"]


def test_completed_empty_scan_reports_waiting_not_recovery(pipeline, monkeypatch, tmp_path):
    _, original = pipeline
    def source(request):
        if request['action'] == 'prepare':
            return {'source': {}, 'table': request['table'], 'rows': [],
                    'next_after_id': 0, 'scan_complete': True}
        return original(request)
    monkeypatch.setattr(pressure, 'source', source)
    assert pressure.run(execute=True) == 0
    assert json.loads((tmp_path / 'pressure-status.json').read_text())['state'] == 'waiting_for_eligible_history'


def test_pending_reclaim_survives_later_prepare_failure(pipeline, monkeypatch, tmp_path):
    events, original = pipeline
    count = 0
    def source(request):
        nonlocal count
        if request['action'] == 'prepare':
            count += 1
            if count > 1:
                raise RuntimeError('source prepare failed: QueryCanceled SQLSTATE=57014')
        return original(request)
    monkeypatch.setattr(pressure, 'source', source)
    monkeypatch.setattr(sys, 'argv', ['pressure_archive.py', '--run'])
    assert pressure.main() == 1
    state = json.loads((tmp_path / 'pressure-status.json').read_text())
    assert state['reclaim_required'] and state['requires_attention']
    monkeypatch.setattr(pressure, 'source', original)
    monkeypatch.setattr(pressure, 'require_archived_batch', lambda _: events.append('reverified'))
    monkeypatch.setattr(pressure, 'require_reclaim_reserve', lambda _: None)
    monkeypatch.setattr(pressure, 'postgres_relation', lambda _: {'table_bytes': pressure.GIB})
    assert pressure.run(execute=True, retry=True) == 0
    assert events.count('delete') == 1 and 'reverified' in events


def test_reclaim_retry_zero_bytes_is_idempotent(monkeypatch, tmp_path):
    monkeypatch.setattr(pressure, 'STATE', tmp_path)
    monkeypatch.setattr(pressure, 'require_archived_batch', lambda _: None)
    monkeypatch.setattr(pressure, 'postgres_relation', lambda _: {'table_bytes': 30})
    monkeypatch.setattr(pressure, 'require_reclaim_reserve', lambda _: None)
    monkeypatch.setattr(pressure, 'disk_state', lambda: space(55, .87))
    monkeypatch.setattr(pressure, 'source', lambda _: {'relation_reclaimed_bytes': 0})
    previous = {'table': 'market_data', 'batch_id': 'verified', 'sha256': 'a'*64}
    assert pressure.resume_reclaim(previous, {'source': {}, 'table_bytes': {'market_data': 30}}, 0) == 0
    assert not json.loads((tmp_path / 'pressure-status.json').read_text()).get('requires_attention')


def test_completed_small_table_waits_for_other_table_across_runs(monkeypatch, tmp_path):
    monkeypatch.setattr(pressure, 'STATE', tmp_path)
    expected = {'system_id': '1'}
    pressure.advance_scan({'source': expected, 'table': 'market_data',
                           'next_after_id': 0, 'scan_complete': True})
    pressure.advance_scan({'source': expected, 'table': 'market_candles',
                           'next_after_id': 2000, 'scan_complete': False})
    pressure.reset_completed_scan(expected)
    monkeypatch.setattr(pressure, 'source', lambda _: pytest.fail('completed table rescanned'))
    assert pressure.prepare_batch(expected, 'market_data')['scan_complete']
    pressure.advance_scan({'source': expected, 'table': 'market_candles',
                           'next_after_id': 0, 'scan_complete': True})
    pressure.reset_completed_scan(expected)
    assert not list(tmp_path.glob('scan-*.json'))
