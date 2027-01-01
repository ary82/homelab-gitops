#!/usr/bin/env python3
"""Consistent restic backup of an app's volumes.

1. Every SQLite database found under SQLITE_DIRS (default: BACKUP_PATHS) is copied
   with SQLite's online backup API into /snapshot/<original path> and integrity-checked.
   Copying a live SQLite file directly can capture a half-written database.
2. restic backs up /snapshot plus BACKUP_PATHS, excluding the live database files
   (and their -wal/-shm/-journal) and BACKUP_EXCLUDES (absolute directory paths).
3. Healthchecks.io: /start, then /<exit code> with the log tail as the body.

Restore: restore the snapshot, put /snapshot/<path>/<db> back at <path>/<db>, and
copy the other files back as they are.

Env: BACKUP_TAG, BACKUP_PATHS, BACKUP_EXCLUDES, SQLITE_DIRS, SQLITE_CHECK, HEALTHCHECK_URL,
RESTIC_REPOSITORY, RESTIC_PASSWORD. SQLITE_CHECK is integrity_check (default), or quick_check
to skip comparing indexes with their tables, for an app whose SQLite computes them differently.
The restic binary is at /tools/restic.
"""
import os
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

RESTIC = "/tools/restic"
SNAPSHOT = Path("/snapshot")
TAG = os.environ["BACKUP_TAG"]
PATHS = os.environ["BACKUP_PATHS"].split()
EXCLUDES = os.environ.get("BACKUP_EXCLUDES", "").split()
SQLITE_DIRS = os.environ.get("SQLITE_DIRS", "").split() or PATHS
SQLITE_CHECK = os.environ.get("SQLITE_CHECK", "integrity_check")
HC = os.environ.get("HEALTHCHECK_URL", "").rstrip("/")

if SQLITE_CHECK not in ("integrity_check", "quick_check"):  # an unknown PRAGMA is silently ignored
    sys.exit(f"bad SQLITE_CHECK: {SQLITE_CHECK}")

log = []


def say(msg):
    print(msg, flush=True)
    log.append(msg)


def ping(suffix, body=None):
    if not HC:
        return
    req = urllib.request.Request(f"{HC}/{suffix}", data=body, headers={"User-Agent": "homelab-backup"})
    try:
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as e:  # dont fail if Healthchecks is down/unreachable
        print(f"healthchecks ping failed: {e}", file=sys.stderr)


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if p.stdout.strip():
        say(p.stdout.rstrip())
    return p.returncode


def excluded(path):
    return any(str(path) == e or str(path).startswith(e.rstrip("/") + "/") for e in EXCLUDES)


def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def snapshot_databases():
    dbs = []
    for root in SQLITE_DIRS:
        for path in sorted(Path(root).rglob("*")):
            if path.is_symlink() or not path.is_file() or excluded(path) or not is_sqlite(path):
                continue
            dest = SNAPSHOT / path.relative_to("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
                result = dst.execute(f"PRAGMA {SQLITE_CHECK}").fetchone()[0]
            finally:
                src.close()
                dst.close()
            if result != "ok":
                raise RuntimeError(f"{SQLITE_CHECK} failed for copy of {path}: {result}")
            say(f"snapshot {path} ({dest.stat().st_size} bytes, {SQLITE_CHECK} ok)")
            dbs.append(path)
    return dbs


def main():
    ping("start")
    rc = 1
    try:
        dbs = snapshot_databases()
        check = subprocess.run([RESTIC, "cat", "config"], capture_output=True, text=True)
        if check.returncode == 10:  # repository does not exist (restic >= 0.17)
            if run([RESTIC, "init"]) != 0:
                raise RuntimeError("restic init failed")
        elif check.returncode != 0:  # e.g. 12 = wrong password, or the server is unreachable
            raise RuntimeError(f"cannot open repository (exit {check.returncode}): {check.stderr.strip()}")
        # /snapshot only when there is something in it: the path set must stay stable,
        # or restic can't find the parent snapshot and re-reads everything once
        cmd = [RESTIC, "backup", "--host", "selenebox", "--tag", TAG, *([str(SNAPSHOT)] if dbs else []), *PATHS]
        for e in EXCLUDES:
            cmd += ["--exclude", e]
        for db in dbs:
            for suffix in ("", "-wal", "-shm", "-journal"):
                cmd += ["--exclude", f"{db}{suffix}"]
        rc = run(cmd)
    except Exception as e:
        say(f"ERROR: {e!r}")
        rc = 1
    ping(str(rc), "\n".join(log)[-10000:].encode())
    sys.exit(rc)


if __name__ == "__main__":
    main()
