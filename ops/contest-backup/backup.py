#!/usr/bin/env python3
"""Contest service backups on the dedicated Docker volume. No host mounts in restore drills."""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import select
import socket
import time
import uuid
import subprocess as sp
import tempfile

HOME = Path(__file__).resolve().parent
STARTED = int(time.time())
DEPLOY = Path.home() / "zerone-online-judge"
IMAGE = "zoj-contest-archive:1"
VOLUME = "zoj-contest-archive"
TAG = "contest-v1"
PG = "deploy-postgres-1"
REDIS = "deploy-redis-1"
BASE = ["docker", "run", "--rm", "--network=none", "--security-opt=no-new-privileges",
        "--cpus=1.5", "--pids-limit=128", "--tmpfs=/tmp:rw,nodev,nosuid,noexec,size=128m"]
READER = [*BASE, "--read-only", "--cap-drop=ALL", "--cap-add=DAC_OVERRIDE", "--memory=1500m"]
ARCHIVE = ["--mount", f"type=volume,src={VOLUME},dst=/archive,volume-nocopy",
           "--mount", f"type=bind,src={HOME / 'recovery.key'},dst=/run/backup.key,readonly"]


def run(*args, **kwargs):
    kwargs.setdefault("timeout", 120 if args[:2] != ("docker", "run") or "blkid" in args else 7200)
    return sp.run(args, check=True, stdout=sp.PIPE, **kwargs).stdout


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def verify_disk():
    require(socket.gethostname() == "zoj-app", "Unexpected host")
    key = HOME / "recovery.key"
    require(key.is_file() and key.stat().st_mode & 0o077 == 0 and key.stat().st_size >= 32,
            "Missing or exposed recovery key")
    device = "/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi1"
    options = json.loads(run("docker", "volume", "inspect", VOLUME))[0]["Options"]
    require(options["device"] == device and options["type"] == "ext4", "Wrong backup device")
    uuid = (HOME / "expected-uuid").read_text().strip()
    marker = run("docker", "exec", "zoj-contest-backup", "sh", "-ec",
                 "mountpoint -q /archive && test -s /archive/restic/config && cat /archive/volume-id")
    require(len(uuid) == 36 and marker.decode().strip() == uuid, "Wrong volume ID")
    require(run(*READER, "--device", device + ":/dev/backup:r", "--entrypoint", "blkid", IMAGE,
                "-p", "-s", "UUID", "-o", "value", "/dev/backup").decode().strip() == uuid,
            "Backup disk was replaced")


def restic(*args, mounts=()):
    if args[:2] == ("backup", "--json"):
        return save_snapshot([*READER, *ARCHIVE, *mounts, IMAGE, *args])
    return run(*READER, *ARCHIVE, *mounts, IMAGE, *args,
               timeout=120 if args[:2] == ("cat", "snapshot") else 7200)


def mark(name, value, *, quiet=False):
    path = HOME / name
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(value, sort_keys=True) + "\n")
    tmp.replace(path)
    if not quiet:
        print(name, json.dumps(value, sort_keys=True), flush=True)


def volume(name):
    run("docker", "volume", "inspect", name)
    return f"type=volume,src={name},dst=/{name},readonly,volume-nocopy"


def bind(src, dest, *, ro=True):
    return f"type=bind,src={src},dst={dest}" + (",readonly" if ro else "")


def progress(stage, **values):
    try:
        mark("progress.json", {"pid": os.getpid(), "started": STARTED, "stage": stage, **values}, quiet=True)
    except OSError:
        pass


def save_snapshot(command):
    # A wedged Docker attach used to hold both the deploy and backup locks forever.
    # A unique name lets us clean up only this invocation, even before it starts.
    name = "zoj-contest-snapshot-" + uuid.uuid4().hex
    command[2:2] = ["--name", name]
    with tempfile.TemporaryFile() as output:
        with sp.Popen(command, stdout=output) as process:
            deadline = time.monotonic() + 660
            while process.poll() is None:
                if time.monotonic() >= deadline:
                    process.kill()
                    sp.run(["docker", "rm", "-f", name], timeout=20, check=False)
                    raise TimeoutError("Timed out waiting for Contest snapshot")
                try:
                    process.wait(timeout=1)
                except sp.TimeoutExpired:
                    length = os.fstat(output.fileno()).st_size
                    lines = os.pread(output.fileno(), 65536, max(0, length - 65536)).splitlines()
                    for line in reversed(lines):
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("message_type") == "status":
                            done, total = row.get("bytes_done", 0), row.get("total_bytes", 0)
                            if type(done) == type(total) == int and 0 <= done <= total:
                                progress("copying", done=done, total=total)
                            break
            require(process.returncode == 0, "Restic backup failed")
        output.seek(0)
        return output.read()


INVENTORY = """
SELECT json_build_object(
  'counts', json_build_object(
    'contests', (SELECT count(*) FROM contests),
    'deleted', (SELECT count(*) FROM contests WHERE deleted_at IS NOT NULL),
    'problems', (SELECT count(*) FROM problems),
    'submissions', (SELECT count(*) FROM submissions),
    'teams', (SELECT count(*) FROM participant_teams)),
  'contests', COALESCE((SELECT json_agg(row_to_json(c)) FROM (
    SELECT title, deleted_at IS NOT NULL AS deleted,
      (SELECT count(*) FROM problems p WHERE p.contest_id=t.contest_id) AS problems,
      (SELECT count(*) FROM submissions s WHERE s.contest_id=t.contest_id) AS submissions,
      (SELECT count(*) FROM participant_teams a WHERE a.contest_id=t.contest_id) AS teams
    FROM contests t ORDER BY deleted_at IS NOT NULL, start_at DESC, contest_id
  ) c), '[]'::json));
"""


def export_database(db):
    # Hold the same read-only snapshot for pg_dump and the administrator's list.
    with sp.Popen(["docker", "exec", "-i", PG, "sh", "-ec",
                   'exec psql -XAtq -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
                  stdin=sp.PIPE, stdout=sp.PIPE, text=True) as session:
        try:
            session.stdin.write("SET idle_in_transaction_session_timeout='8min';\n"
                                "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
                                "SELECT pg_export_snapshot();\n")
            session.stdin.flush()
            require(select.select([session.stdout], [], [], 30)[0], "Postgres export timeout")
            snapshot = session.stdout.readline().strip()
            require(re.fullmatch(r"[A-Fa-f0-9-]+", snapshot), "Postgres snapshot missing")
            pg_dump('exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --snapshot=' + snapshot,
                    db / "contest.dump")
            output, _ = session.communicate(INVENTORY + "COMMIT;\n", timeout=60)
            require(session.returncode == 0, "Contest catalog unavailable")
            result = json.loads(output)
            require(len(result["contests"]) == result["counts"]["contests"], "Invalid contest inventory")
            (db / "inventory.json").write_text(json.dumps(result, ensure_ascii=False))
            return result
        finally:
            if session.poll() is None:
                session.kill()
                session.wait()


def pg_dump(command, file):
    with file.open("xb") as out:
        sp.run(["docker", "exec", PG, "sh", "-ec", command], check=True, stdout=out, timeout=360)
    require(file.stat().st_size > 0, "Empty PostgreSQL export")


def backup(tmp, started):
    # PostgreSQL provides a consistent MVCC snapshot and Redis exports its own RDB.
    db = tmp / "database"
    db.mkdir()
    progress("database")
    captured = int(time.time())
    inventory = export_database(db)
    pg_dump('exec pg_dumpall -U "$POSTGRES_USER" --globals-only', db / "roles.sql")
    progress("redis")
    with (db / "cache.rdb").open("xb") as out:
        sp.run(["docker", "exec", REDIS, "redis-cli", "--rdb", "-"], check=True, stdout=out, timeout=360)
    require((db / "cache.rdb").stat().st_size > 0, "Empty Redis export")
    deploy = DEPLOY / "backend-v1/deploy"
    paths = [bind(db, "/database"), bind(deploy / "env", "/config/env"),
             bind(deploy / "compose.backend.yaml", "/config/compose.backend.yaml"),
             volume("deploy_minio_data"), volume("deploy_package_operations")]
    media = run("docker", "inspect", "--format", "{{range .Mounts}}{{.Name}} {{end}}", "deploy-minio-1")
    require(b"deploy_minio_data" in media.split(), "Object store volume has changed")
    sources = ["/database", "/config", "/deploy_minio_data", "/deploy_package_operations"]
    mounts = [arg for path in paths for arg in ("--mount", path)]
    progress("copying")
    out = restic("backup", "--json", "--tag", TAG, "--host", "zoj-app",
                 "--exclude", "/deploy_minio_data/.minio.sys/tmp", *sources, mounts=mounts)
    summary = json.loads(out.splitlines()[-1])
    require(summary["message_type"] == "summary" and summary["total_files_processed"] > 3,
            "Incomplete backup")
    snapshot = summary["snapshot_id"]
    progress("finalizing")
    require(restic("cat", "snapshot", snapshot), "Snapshot is unreadable")
    previous = HOME / "last-success"
    history = json.loads(previous.read_text()).get("history", []) if previous.exists() else []
    entry = {"snapshot": snapshot[:8], "files": summary["total_files_processed"],
             "bytes": summary["total_bytes_processed"], "added": summary.get("data_added_packed"),
             "started": started, "captured": captured, "finished": int(time.time()),
             "counts": inventory["counts"]}
    mark("last-success", {**entry, "snapshot": snapshot, "contests": inventory["contests"],
                          "history": [entry, *history[:7]]}, quiet=True)
    print("last-success", snapshot[:8], entry["counts"]["contests"], flush=True)


def maintain():
    day = dt.datetime.now(dt.timezone.utc).weekday()
    restic("check", "--read-data-subset", f"{day + 1}/7")
    restic("forget", "--tag", TAG, "--host", "zoj-app", "--group-by", "host",
           "--keep-within", "1d", "--keep-hourly", "72", "--keep-daily", "30",
           "--keep-weekly", "12", "--keep-monthly", "12", "--keep-tag", "pinned",
           *(["--prune"] if day == 6 else []))
    mark("last-check", {"subset": day + 1})


DRILL = r"""
set -euo pipefail
export PGDATA=/var/lib/postgresql/data PGHOST=/tmp PGUSER=postgres
chown postgres "$PGDATA"
gosu postgres initdb -D "$PGDATA" -A trust --no-locale -E UTF8 >/dev/null
gosu postgres pg_ctl -D "$PGDATA" -o "-c listen_addresses='' -k /tmp" -w start >/dev/null
createdb drill
pg_restore -e -O -x -d drill
psql -XAtq -v ON_ERROR_STOP=1 -d drill -c "SELECT count(*) FROM contests;
SELECT count(*) FROM problems; SELECT count(*) FROM submissions;"
psql -XAtq -v ON_ERROR_STOP=1 -d drill -c "SELECT storage_key FROM problem_assets
UNION SELECT input_storage_key FROM testcases UNION SELECT output_storage_key FROM testcases;"
gosu postgres pg_ctl -D "$PGDATA" -m fast -w stop >/dev/null
"""


def drill(tmp):
    snapshot = json.loads((HOME / "last-success").read_text())["snapshot"]
    restic("check", "--read-data")
    restic("restore", snapshot, "--verify", "--include", "/database", "--target", "/verify",
           mounts=["--cap-add=CHOWN", "--cap-add=FOWNER", "--mount", bind(tmp, "/verify", ro=False)])
    db = tmp / "database"
    with (db / "contest.dump").open("rb") as backup_file:
        result = run(*BASE, "-i", "--memory=1g", "--tmpfs=/var/lib/postgresql/data:rw,size=768m",
                     "--entrypoint", "bash", "postgres:16", "-c", DRILL, stdin=backup_file)
    lines = result.decode().splitlines()
    counts = [int(value) for value in lines[:3]]
    require(len(counts) == 3 and min(counts) > 0, "Expected non-empty restored database")
    if (db / "inventory.json").exists():
        recorded = json.loads((db / "inventory.json").read_text())["counts"]
        require(counts == [recorded[k] for k in ("contests", "problems", "submissions")],
                "Restored counts differ from snapshot inventory")
    run(*BASE, "--mount", bind(db, "/verify"), "--entrypoint", "redis-check-rdb",
        "redis:7", "/verify/cache.rdb")
    # Read object metadata from the actual snapshot as a separate restore check.
    bucket = "/deploy_minio_data/zerone"
    listing = restic("ls", "--json", "--recursive", snapshot, bucket)
    paths = {node["path"] for node in map(json.loads, listing.splitlines()) if node.get("name") == "xl.meta"}
    missing = sum(f"{bucket}/{key}/xl.meta" not in paths for key in lines[3:])
    require(paths and len(lines) > 3, "Empty object store or problem catalog")
    require(not missing, f"{missing} problem objects missing in snapshot")
    mark("last-drill", dict(snapshot=snapshot, contests=counts[0], problems=counts[1],
                            submissions=counts[2], objects=len(paths), references=len(lines)-3))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["backup", "drill", "maintain", "status"])
    args = parser.parse_args()
    os.umask(0o077)
    with contextlib.ExitStack() as stack:
        for lock in (HOME / "run.lock", DEPLOY / "service-backup-deploy.lock"):
            stream = stack.enter_context(lock.open("a"))
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "backup":
            started = int(time.time())
            progress("preparing")
            try:
                verify_disk()
                with tempfile.TemporaryDirectory(dir="/dev/shm", prefix="zoj-db-") as tmp:
                    backup(Path(tmp), started)
            except Exception:
                progress("failed", failed=int(time.time()))
                raise
            progress("complete")
            return
        verify_disk()
        if args.action == "status":
            print(restic("snapshots", "--tag", TAG, "--latest", "3").decode())
        elif args.action == "maintain":
            maintain()
        else:
            temp = stack.enter_context(tempfile.TemporaryDirectory(dir="/dev/shm", prefix="zoj-db-"))
            drill(Path(temp))


if __name__ == "__main__":
    main()
