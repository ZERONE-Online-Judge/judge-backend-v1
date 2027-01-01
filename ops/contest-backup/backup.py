#!/usr/bin/env python3
"""Contest service backups on the dedicated Docker volume. No host mounts in restore drills."""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess as sp
import tempfile

HOME = Path(__file__).resolve().parent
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
    return run(*READER, *ARCHIVE, *mounts, IMAGE, *args)


def mark(name, value):
    path = HOME / name
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(value, sort_keys=True) + "\n")
    tmp.replace(path)
    print(name, json.dumps(value, sort_keys=True), flush=True)


def volume(name):
    run("docker", "volume", "inspect", name)
    return f"type=volume,src={name},dst=/{name},readonly,volume-nocopy"


def bind(src, dest, *, ro=True):
    return f"type=bind,src={src},dst={dest}" + (",readonly" if ro else "")


def pg_dump(command, file):
    with file.open("xb") as out:
        sp.run(["docker", "exec", PG, "sh", "-ec", command], check=True, stdout=out)
    require(file.stat().st_size > 0, "Empty PostgreSQL export")


def backup(tmp):
    # PostgreSQL provides a consistent MVCC snapshot and Redis exports its own RDB.
    db = tmp / "database"
    db.mkdir()
    pg_dump('exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc', db / "contest.dump")
    pg_dump('exec pg_dumpall -U "$POSTGRES_USER" --globals-only', db / "roles.sql")
    with (db / "cache.rdb").open("xb") as out:
        sp.run(["docker", "exec", REDIS, "redis-cli", "--rdb", "-"], check=True, stdout=out)
    require((db / "cache.rdb").stat().st_size > 0, "Empty Redis export")
    deploy = DEPLOY / "backend-v1/deploy"
    paths = [bind(db, "/database"), bind(deploy / "env", "/config/env"),
             bind(deploy / "compose.backend.yaml", "/config/compose.backend.yaml"),
             volume("deploy_minio_data"), volume("deploy_package_operations")]
    media = run("docker", "inspect", "--format", "{{range .Mounts}}{{.Name}} {{end}}", "deploy-minio-1")
    require(b"deploy_minio_data" in media.split(), "Object store volume has changed")
    sources = ["/database", "/config", "/deploy_minio_data", "/deploy_package_operations"]
    mounts = [arg for path in paths for arg in ("--mount", path)]
    out = restic("backup", "--json", "--tag", TAG, "--host", "zoj-app",
                 "--exclude", "/deploy_minio_data/.minio.sys/tmp", *sources, mounts=mounts)
    summary = json.loads(out.splitlines()[-1])
    require(summary["message_type"] == "summary" and summary["total_files_processed"] > 3,
            "Incomplete backup")
    snapshot = summary["snapshot_id"]
    require(restic("cat", "snapshot", snapshot), "Snapshot is unreadable")
    mark("last-success", {"snapshot": snapshot, "files": summary["total_files_processed"],
                          "bytes": summary["total_bytes_processed"]})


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
        verify_disk()
        if args.action == "status":
            print(restic("snapshots", "--tag", TAG, "--latest", "3").decode())
        elif args.action == "maintain":
            maintain()
        else:
            temp = stack.enter_context(tempfile.TemporaryDirectory(dir="/dev/shm", prefix="zoj-db-"))
            (backup if args.action == "backup" else drill)(Path(temp))


if __name__ == "__main__":
    main()
