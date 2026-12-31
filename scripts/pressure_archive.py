"""Capacity-triggered, verified D-drive archival with bounded source reclamation."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import uuid

import archive_to_windows as archive

GIB = 1024**3
STATE = Path("/home/vkwofm/.local/state/tradingview-archive")
SOURCE_WORKER = Path(__file__).with_name("pressure_archive_source.py")
CONTEXT = "k3d-dev-cluster"
TABLES = ("market_candles", "market_data")
FIELDS = {
    "market_candles": "id,job_id,collector,symbol,interval,candle_time,payload,collected_at",
    "market_data": "id,job_id,collector,symbol,payload,collected_at",
}
# Four daily cycles can process up to 800k rows per table, above observed intake.
MAX_BATCHES = 100
PREPARE_FALLBACK_LIMIT = 500
RECLAIM_TIMEOUT_SECONDS = 35 * 60


def canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def disk_state(path: str | Path = "/") -> dict:
    usage = shutil.disk_usage(path)
    return {"total": usage.total, "free": usage.free,
            "used_ratio": usage.used / max(1, usage.used + usage.free)}


def pressured(state: dict, rewrite_reserve: int = 0) -> bool:
    return state["free"] <= max(60 * GIB, rewrite_reserve + 20 * GIB) or state["used_ratio"] >= 0.85


def recovered(state: dict, rewrite_reserve: int = 0) -> bool:
    return state["free"] >= max(80 * GIB, rewrite_reserve + 40 * GIB) and state["used_ratio"] <= 0.80


def source(request: dict) -> dict:
    if request.get("action") == "reclaim":
        return reclaim_source(request)
    timeout = RECLAIM_TIMEOUT_SECONDS if request.get("action") == "reclaim" else 55
    result = subprocess.run([
        "kubectl", "--context", CONTEXT, f"--request-timeout={timeout - 5}s", "exec", "-i", "-n", "default",
        "deployment/tradingview", "--", "python", "-c", SOURCE_WORKER.read_text(),
    ], input=canonical(request), capture_output=True, timeout=timeout)
    if result.returncode:
        # Do not expose environment values or payloads in exception traces.
        try:
            error = json.loads(result.stdout)
        except (ValueError, UnicodeError):
            error = {}
        raise RuntimeError(f"source {request['action']} failed: {error.get('error_type', 'transport')} "
                           f"SQLSTATE={error.get('sqlstate')}; no further source cleanup")
    return json.loads(result.stdout)


def prepare_batch(expected: dict, table: str) -> dict:
    cursor_path = STATE / f"scan-{table}.json"
    cursor = json.loads(cursor_path.read_text()) if cursor_path.exists() else {}
    if cursor.get("source") == expected and cursor.get("complete"):
        return {"source": expected, "table": table, "rows": [],
                "next_after_id": 0, "scan_complete": True}
    after_id = cursor.get("after_id", 0) if cursor.get("source") == expected else 0
    request = {"action": "prepare", "expected_source": expected, "table": table,
               "after_id": after_id}
    try:
        return source(request)
    except RuntimeError as exc:
        if "QueryCanceled SQLSTATE=57014" not in str(exc):
            raise
    return source({**request, "limit": PREPARE_FALLBACK_LIMIT})


def advance_scan(batch: dict) -> None:
    """Advance only after verified deletion, or after an empty protected page."""
    if "next_after_id" not in batch:
        return
    target = STATE / f"scan-{batch['table']}.json"
    temporary = target.with_suffix(".tmp")
    with temporary.open("w") as output:
        json.dump({"source": batch["source"], "after_id": batch["next_after_id"],
                   "complete": batch.get("scan_complete", False)}, output)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(target)


def reset_completed_scan(expected: dict) -> None:
    paths = [STATE / f"scan-{table}.json" for table in TABLES]
    cursors = [json.loads(path.read_text()) if path.exists() else {} for path in paths]
    if all(cursor.get("source") == expected and cursor.get("complete") for cursor in cursors):
        for path in paths:
            path.unlink()


def postgres_relation(table: str) -> dict:
    if table not in TABLES:
        raise ValueError("table outside archival scope")
    query = (
        "SELECT json_build_object('system_id',system_identifier::text,"
        "'database',current_database(),'table_bytes',pg_total_relation_size("
        + archive.literal(table)
        + "::regclass),'last_analyze',(SELECT last_analyze FROM pg_stat_user_tables WHERE relname="
        + archive.literal(table)
        + ")) FROM pg_control_system()"
    )
    result = subprocess.run([
        "kubectl", "--context", CONTEXT, f"--request-timeout={RECLAIM_TIMEOUT_SECONDS - 5}s",
        "exec", "-i", "-n", "default", "statefulset/tradingview-postgres", "--", "sh", "-c",
        'exec psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"',
        "archive-reclaim-metadata", query,
    ], capture_output=True, text=True, timeout=RECLAIM_TIMEOUT_SECONDS)
    if result.returncode:
        raise RuntimeError("source reclaim metadata failed; no source cleanup")
    return json.loads(result.stdout)


def reclaim_source(request: dict) -> dict:
    table = request["table"]
    before = postgres_relation(table)
    expected = request["expected_source"]
    if {key: before[key] for key in ("system_id", "database")} != {
        key: expected[key] for key in ("system_id", "database")
    }:
        raise RuntimeError("source identity changed before reclaim")
    if before["table_bytes"] > int(request["max_table_bytes"]):
        raise RuntimeError("table grew beyond reserved rewrite budget")
    options = (
        "-c statement_timeout=1800000 -c lock_timeout=1000 -c temp_file_limit=8388608 "
        "-c max_parallel_maintenance_workers=0"
    )
    result = subprocess.run([
        "kubectl", "--context", CONTEXT, f"--request-timeout={RECLAIM_TIMEOUT_SECONDS - 5}s",
        "exec", "-i", "-n", "default", "statefulset/tradingview-postgres", "--", "sh", "-c",
        'PGOPTIONS="$1" exec psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" '
        '-d "$POSTGRES_DB" -c "$2"',
        "archive-reclaim", options, f"VACUUM (FULL, ANALYZE) {table}",
    ], capture_output=True, text=True, timeout=RECLAIM_TIMEOUT_SECONDS)
    if result.returncode:
        # 고정 오류 분류만 보존하며 원문 stderr/접속 정보는 기록하지 않는다.
        diagnostic = result.stderr.casefold()
        if "statement timeout" in diagnostic:
            error = "QueryCanceled SQLSTATE=57014"
        elif "lock timeout" in diagnostic:
            error = "LockNotAvailable SQLSTATE=55P03"
        else:
            error = "transport SQLSTATE=None"
        raise RuntimeError(f"source reclaim failed: {error}; no further source cleanup")
    after = postgres_relation(table)
    return {
        "table_before_bytes": before["table_bytes"],
        "table_after_bytes": after["table_bytes"],
        "relation_reclaimed_bytes": max(0, before["table_bytes"] - after["table_bytes"]),
    }


def save_state(value: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    value = {**value, "updated_at": datetime.now(timezone.utc).isoformat()}
    target = STATE / "pressure-status.json"
    temporary = target.with_suffix(".tmp")
    with temporary.open("w") as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(target)
    directory = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    archive.report("pressure_archive", **value)


def require_backing_filesystem(expected: dict) -> None:
    identity_query = ("SELECT json_build_object('system_id',system_identifier::text,"
                      "'database',current_database()) FROM pg_control_system()")
    result = subprocess.run([
        "kubectl", "--context", CONTEXT, "--request-timeout=15s", "exec", "-n", "default",
        "statefulset/tradingview-postgres", "--", "sh", "-c",
        'df -kP "$PGDATA" | tail -n 1; exec psql -X -At -v ON_ERROR_STOP=1 '
        '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -c ' + shlex.quote(identity_query),
    ], capture_output=True, text=True, check=True, timeout=20)
    lines = result.stdout.splitlines()
    fields = lines[0].split() if lines else []
    root = subprocess.run(["findmnt", "-n", "-o", "SOURCE", "/"],
                          capture_output=True, text=True, check=True, timeout=5).stdout.strip()
    if not fields or fields[0] != root:
        raise RuntimeError("PostgreSQL volume is not on the monitored WSL root device")
    actual = json.loads(lines[1])
    if actual != {key: expected[key] for key in ("system_id", "database")}:
        raise RuntimeError("app database does not match the monitored PostgreSQL instance")


def require_reserves(table_bytes: int) -> None:
    reserve = table_bytes * 2 + 20 * GIB
    if disk_state()["free"] < reserve or disk_state("/mnt/c")["free"] < reserve:
        raise RuntimeError("insufficient WSL/C temporary rewrite reserve; source preserved")
    archive.require_archive_volume()
    if disk_state(archive.ROOT)["free"] < 50 * GIB:
        raise RuntimeError("D free space below 50GiB reserve; source preserved")


def require_reclaim_reserve(table_bytes: int) -> None:
    """A verified, already-deleted batch only needs one bounded source rewrite."""
    reserve = int(table_bytes * 1.1) + 10 * GIB
    if disk_state()["free"] < reserve:
        raise RuntimeError("insufficient WSL rewrite reserve; archived source remains preserved")
    archive.require_archive_volume()


def require_archived_batch(previous: dict) -> None:
    batch_id = previous.get("batch_id")
    table = previous.get("table")
    digest = previous.get("sha256")
    if not isinstance(batch_id, str) or table not in TABLES or not isinstance(digest, str):
        raise RuntimeError("reclaim retry lacks a verified archive identity")
    value = json.loads(archive.psql(
        "SELECT json_build_object('manifest',manifest,'snapshot',snapshot) "
        "FROM archive_meta.pressure_batches WHERE batch_id=" + archive.literal(batch_id),
        archive.DATABASE,
        "archive_reader",
    ))
    manifest = value.get("manifest", {}) if isinstance(value, dict) else {}
    snapshot = value.get("snapshot") if isinstance(value, dict) else None
    if (
        not isinstance(snapshot, dict)
        or manifest.get("sha256") != digest
        or manifest.get("table") != table
        or hashlib.sha256(canonical(snapshot)).hexdigest() != digest
    ):
        raise RuntimeError("reclaim retry archive verification failed; source preserved")


def resume_reclaim(previous: dict, inspect: dict, rewrite_reserve: int) -> int:
    table = previous["table"]
    require_archived_batch(previous)
    observed = postgres_relation(table)
    if (
        str(previous.get("reason", "")).startswith("source reclaim failed: transport")
        and observed.get("last_analyze") is not None
    ):
        failed_at = datetime.fromisoformat(previous["updated_at"])
        analyzed_at = datetime.fromisoformat(observed["last_analyze"])
        if analyzed_at > failed_at:
            after = disk_state()
            state = "recovered" if recovered(after, rewrite_reserve) else "partial"
            save_state({"state": state, "pressure_active": state == "partial",
                        "source_deleted_rows": 0, "disk": after,
                        "reconciled_batch_id": previous["batch_id"],
                        "reconciled_after_transport": True})
            return 0
    table_bytes = inspect["table_bytes"][table]
    require_reclaim_reserve(table_bytes)
    before = disk_state()
    save_state({**previous, "state": "reclaim_pending", "requires_attention": True,
                "reason": "verified archive reclaim is in progress",
                "reclaim_required": True,
                "table_before_bytes": observed["table_bytes"],
                "disk_before_free": before["free"]})
    result = source({
        "action": "reclaim",
        "expected_source": inspect["source"],
        "table": table,
        "max_table_bytes": int(table_bytes * 1.1) + GIB,
    })
    after = disk_state()
    archive.report("reclaimed_retry", table=table, disk_before=before, disk_after=after, **result)
    # Relation shrink is the direct evidence that VACUUM FULL returned source bytes.
    # Whole-filesystem free space can still fall while unrelated collectors write concurrently.
    # A confirmed successful rewrite can reclaim zero bytes after a crash before
    # deletion or after an already-completed rewrite. It is safe to revisit rows.
    if recovered(after, rewrite_reserve):
        save_state({"state": "recovered", "source_deleted_rows": 0, "disk": after})
    else:
        save_state({"state": "partial", "pressure_active": True,
                    "source_deleted_rows": 0, "disk": after,
                    "reconciled_batch_id": previous["batch_id"]})
    return 0


def initialize_sink(expected: dict) -> None:
    archive.require_archive_volume()
    settings = json.loads(archive.psql("""SELECT json_build_object(
      'directory',current_setting('data_directory'), 'fsync',current_setting('fsync'),
      'sync',current_setting('synchronous_commit'))""", archive.DATABASE))
    if (settings["directory"].replace("\\", "/").rstrip("/").lower() != "d:/postgresql/data"
            or settings["fsync"] != "on" or settings["sync"] != "on"):
        raise RuntimeError("archive durability or D data directory verification failed")
    columns = json.loads(archive.psql("""SELECT json_agg(json_build_array(
      table_name,column_name,udt_name,is_nullable) ORDER BY table_name,ordinal_position)
      FROM information_schema.columns WHERE table_schema='public'
      AND table_name IN ('jobs','market_data','market_candles')""", archive.DATABASE))
    if hashlib.sha256(json.dumps(columns).encode()).hexdigest() != expected["schema_sha256"]:
        raise RuntimeError("source/archive typed schema mismatch; source preserved")
    archive.psql("""CREATE SCHEMA IF NOT EXISTS archive_meta;
      CREATE TABLE IF NOT EXISTS archive_meta.pressure_batches (
        batch_id text PRIMARY KEY, verified_at timestamptz NOT NULL DEFAULT now(),
        manifest jsonb NOT NULL, snapshot jsonb NOT NULL);
      REVOKE ALL ON archive_meta.pressure_batches FROM PUBLIC;
      GRANT USAGE ON SCHEMA archive_meta TO archive_reader;
      GRANT SELECT ON archive_meta.pressure_batches TO archive_reader;
      CREATE OR REPLACE VIEW archive_meta.migrated_jobs AS
        SELECT b.batch_id, b.verified_at, r.* FROM archive_meta.pressure_batches b,
        LATERAL jsonb_populate_recordset(NULL::public.jobs,b.snapshot->'jobs') r;
      GRANT SELECT ON archive_meta.migrated_jobs TO archive_reader;
    """, archive.DATABASE)
    # Typed, indexed cold rows support symbol/time queries without unpacking every snapshot.
    archive.psql("CREATE SCHEMA IF NOT EXISTS archive_cold; GRANT USAGE ON SCHEMA archive_cold TO archive_reader;",
                 archive.DATABASE)
    for table in TABLES:
        columns = ",".join("r." + archive.ident(c) for c in FIELDS[table].split(","))
        time = "candle_time" if table == "market_candles" else "collected_at"
        archive.psql(f"""CREATE TABLE IF NOT EXISTS archive_cold.{table} (
          batch_id text NOT NULL REFERENCES archive_meta.pressure_batches(batch_id),
          LIKE public.{table}, PRIMARY KEY(batch_id,id));
          CREATE INDEX IF NOT EXISTS cold_{table}_symbol_time ON archive_cold.{table}(collector,symbol,{time});
          GRANT SELECT ON archive_cold.{table} TO archive_reader;
          CREATE OR REPLACE VIEW archive_meta.migrated_{table} AS
            SELECT r.batch_id,b.verified_at,{columns} FROM archive_cold.{table} r
            JOIN archive_meta.pressure_batches b USING(batch_id);
          GRANT SELECT ON archive_meta.migrated_{table} TO archive_reader;
        """, archive.DATABASE)


def persist_and_verify(batch: dict) -> tuple[str, str]:
    batch_id = "pressure_" + uuid.uuid4().hex
    folder = archive.ROOT / "backups/pressure"
    folder.mkdir(exist_ok=True)
    if folder.is_symlink() or folder.resolve().parent != (archive.ROOT / "backups").resolve():
        raise RuntimeError("unexpected recovery folder")
    if (archive.ROOT / "backups").is_symlink():
        raise RuntimeError("recovery directory must remain on the verified D drive")
    data = canonical(batch)
    if len(data) > 32 * 1024**2:
        raise RuntimeError("batch exceeds 32MiB; source preserved")
    digest = hashlib.sha256(data).hexdigest()
    path = folder / (batch_id + ".json.gz")
    with path.open("xb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb") as output:
            output.write(data)
        raw.flush()
        os.fsync(raw.fileno())
    with gzip.open(path, "rb") as stored:
        if hashlib.sha256(stored.read()).hexdigest() != digest:
            raise RuntimeError("D recovery file verification failed")
    manifest = {"sha256": digest, "file": path.name, "source": batch["source"],
                "table": batch["table"], "rows": len(batch["rows"])}
    table = batch["table"]
    if table not in TABLES:
        raise ValueError("unexpected archive table")
    archive.psql("BEGIN; SET LOCAL TIME ZONE 'UTC'; "
                 "INSERT INTO archive_meta.pressure_batches(batch_id,manifest,snapshot) VALUES ("
                 + ",".join(archive.literal(v) for v in (batch_id, json.dumps(manifest), data.decode()))
                 + f"); INSERT INTO archive_cold.{table} SELECT b.batch_id,r.* "
                 f"FROM archive_meta.pressure_batches b, LATERAL jsonb_populate_recordset(NULL::public.{table},"
                 f"b.snapshot->'rows') r WHERE b.batch_id={archive.literal(batch_id)}; COMMIT;", archive.DATABASE)
    # New read-only connection verifies committed database contents, not the write buffer.
    readback = json.loads(archive.psql("SELECT snapshot FROM archive_meta.pressure_batches WHERE batch_id="
                                      + archive.literal(batch_id), archive.DATABASE, "archive_reader"))
    if canonical(readback) != data:
        raise RuntimeError("archive committed readback mismatch; source preserved")
    typed = json.loads(archive.psql("SET TIME ZONE 'UTC'; SELECT jsonb_agg(to_jsonb(r)-'batch_id' ORDER BY id) "
                                   f"FROM archive_cold.{table} r WHERE batch_id={archive.literal(batch_id)};",
                                   archive.DATABASE, "archive_reader"))
    if canonical(typed) != canonical(sorted(batch["rows"], key=lambda r: r["id"])):
        raise RuntimeError("indexed archive row verification failed; source preserved")
    return batch_id, digest


def run(*, execute: bool, retry: bool = False) -> int:
    current = disk_state()
    status_file = STATE / "pressure-status.json"
    previous = json.loads(status_file.read_text()) if status_file.exists() else {}
    resumable = (
        previous.get("reclaim_required", False)
        or str(previous.get("reason", "")).startswith("source reclaim failed:")
        or str(previous.get("reason", "")).startswith("archive SQL failed:")
        or previous.get("reason") in (
            "interrupted batch must be reconciled before retry",
            "verified archive reclaim is in progress",
        )
    )
    if previous.get("requires_attention") and not (retry and resumable):
        archive.report("requires_attention", reason=previous.get("reason"), disk=current)
        return 1
    # Cheap relation-size metadata prevents large future tables from exhausting rewrite headroom
    # before a fixed free-space threshold would ever trigger. No source rows or D are read here.
    inspect = source({"action": "inspect"})
    expected = inspect["source"]
    if execute:
        reset_completed_scan(expected)
    budgets = {t: int(size * 1.1) + GIB for t, size in inspect["table_bytes"].items()}
    rewrite_reserve = max(budgets.values()) * 2 + 20 * GIB
    thresholds = {"trigger_free_bytes": max(60 * GIB, rewrite_reserve + 20 * GIB),
                  "recover_free_bytes": max(80 * GIB, rewrite_reserve + 40 * GIB)}
    if (
        execute
        and retry
        and previous.get("requires_attention")
        and resumable
    ):
        require_backing_filesystem(expected)
        initialize_sink(expected)
        return resume_reclaim(previous, inspect, rewrite_reserve)
    needs_work = pressured(current, rewrite_reserve) or (
        previous.get("pressure_active", False) and not recovered(current, rewrite_reserve)
    )
    if not needs_work:
        if execute:
            save_state({"state": "idle", "disk": current, "source_deleted_rows": 0, **thresholds})
        else:
            archive.report("check", pressure=False, disk=current, **thresholds)
        return 0
    if not execute:
        archive.report("check", pressure=True, disk=current, source_deleted_rows=0, **thresholds)
        return 0
    require_backing_filesystem(expected)
    require_reserves(max(budgets.values()))
    initialize_sink(expected)
    total_deleted = 0
    scanned = False
    completed_scans = set()
    for table in TABLES:
        table_deleted = 0
        for _ in range(MAX_BATCHES):
            if recovered(disk_state(), rewrite_reserve):
                break
            require_reserves(budgets[table])
            batch = prepare_batch(expected, table)
            scanned = scanned or "next_after_id" in batch
            if not batch["rows"]:
                advance_scan(batch)
                if batch.get("scan_complete", True):
                    if "next_after_id" in batch:
                        completed_scans.add(table)
                    break
                continue
            batch_id, digest = persist_and_verify(batch)
            require_reserves(budgets[table])
            if recovered(disk_state(), rewrite_reserve):
                break
            # A durable intent is written before deletion: interrupted/ambiguous operations latch.
            save_state({"state": "deletion_pending", "requires_attention": True,
                        "reason": "interrupted batch must be reconciled before retry",
                        "reclaim_required": True,
                        "batch_id": batch_id, "sha256": digest, "table": table})
            result = source({"action": "delete", "expected_source": expected,
                             "table": table, "rows": batch["rows"]})
            count = len(result["deleted_ids"])
            table_deleted += count
            total_deleted += count
            archive.report("batch_archived", batch_id=batch_id, deleted_rows=count,
                           skipped_changed_or_protected=result["skipped_changed_or_protected"])
            if result["skipped_changed_or_protected"]:
                raise RuntimeError("source rows changed or became protected; archived snapshot preserved")
            advance_scan(batch)
        if table_deleted:
            require_reserves(budgets[table])
            before = disk_state()
            result = source({"action": "reclaim", "expected_source": expected,
                             "table": table, "max_table_bytes": budgets[table]})
            after = disk_state()
            archive.report("reclaimed", table=table, disk_before=before, disk_after=after, **result)
            if result["relation_reclaimed_bytes"] <= 0:
                raise RuntimeError("no measurable physical space reclaimed; further cleanup stopped")
            # 다음 테이블의 조회 실패가 완료된 삭제·공간 회수를 미확정으로 되돌리지 않는다.
            save_state({"state": "partial", "pressure_active": True,
                        "source_deleted_rows": total_deleted, "disk": after,
                        "reconciled_batch_id": batch_id, "reclaimed_table": table,
                        "relation_reclaimed_bytes": result["relation_reclaimed_bytes"]})
            if "table_after_bytes" in result:
                budgets[table] = int(result["table_after_bytes"] * 1.1) + GIB
                rewrite_reserve = max(budgets.values()) * 2 + 20 * GIB
        if recovered(disk_state(), rewrite_reserve):
            save_state({"state": "recovered", "source_deleted_rows": total_deleted, "disk": disk_state()})
            return 0
    if not total_deleted and completed_scans == set(TABLES):
        save_state({"state": "waiting_for_eligible_history", "pressure_active": True,
                    "source_deleted_rows": 0, "disk": disk_state(),
                    "reason": "scan completed without eligible rows; protected history retained"})
        return 0
    if total_deleted or scanned:
        # Resume bounded work next tick only when each rewrite actually returned physical space.
        save_state({"state": "partial", "pressure_active": True,
                    "source_deleted_rows": total_deleted, "disk": disk_state()})
        return 0
    # Never drain protected history just because other WSL data keeps the disk full.
    save_state({"state": "needs_attention", "requires_attention": True,
                "reason": "bounded cycle did not recover target space; review protected data/other disk use",
                "source_deleted_rows": total_deleted, "disk": disk_state()})
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--retry", action="store_true", help="Explicitly retry a reconciled failure")
    args = parser.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            archive.report("already_running")
            return 0
        try:
            return run(execute=args.run, retry=args.retry)
        except Exception as exc:
            previous_path = STATE / "pressure-status.json"
            previous = json.loads(previous_path.read_text()) if previous_path.exists() else {}
            uncertain = bool(previous.get("requires_attention"))
            recovery_pending = previous.get("reclaim_required", False)
            if "source rows changed or became protected" in str(exc):
                recovery_pending = False
            save_state({**previous, "state": "failed" if uncertain else "retry_wait",
                        "requires_attention": uncertain, "reclaim_required": recovery_pending,
                        "disk": disk_state(), "reason": str(exc)})
            return 1


if __name__ == "__main__":
    sys.exit(main())
