"""Periodic consistent backup of the SQLite control-plane DB to NFS, pruned to
the last N. Postgres deployments use their own backup tooling (skipped here).

CLI (run while the control-plane is stopped):
    python -m koyracloud.backup list                 # show available snapshots
    python -m koyracloud.backup restore              # restore the newest snapshot
    python -m koyracloud.backup restore <file.db>    # restore a specific snapshot
DB path comes from $DB_URL, snapshot dir from $KOYRA_BACKUP_DIR (else <db>/backups).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import os
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path


def sqlite_file(db_url: str) -> Path | None:
    prefix = "sqlite:///"
    return Path(db_url[len(prefix):]) if db_url.startswith(prefix) else None


def backup_dir_for(db_file: Path, configured: str = "") -> Path:
    """Resolve the snapshot directory: KOYRA_BACKUP_DIR if set, else <db>/backups."""
    return Path(configured) if configured else db_file.parent / "backups"


def latest_backup(backup_dir: Path) -> Path | None:
    backups = sorted(backup_dir.glob("koyracloud-*.db"))
    return backups[-1] if backups else None


def check_snapshot(path: Path) -> None:
    """Raise ValueError unless ``path`` is a complete, non-empty SQLite database.
    ``immutable`` keeps SQLite from leaving -wal/-shm files beside a snapshot."""
    try:
        # SQLite reads a 0-byte file as a valid empty database, hence the size
        # and the table count.
        if path.stat().st_size == 0:
            raise ValueError(f"{path} is empty (0 bytes)")
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            result = con.execute("PRAGMA integrity_check").fetchone()[0]
            tables = con.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as e:
        raise ValueError(f"{path} is not a usable database: {e}") from e
    if result != "ok":
        raise ValueError(f"{path} is damaged: {result}")
    if not tables:
        raise ValueError(f"{path} holds no tables")


def backup_once(db_file: Path, backup_dir: Path, keep: int,
                stamp: str | None = None) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = stamp or dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = backup_dir / f"koyracloud-{stamp}.db"
    # Written under another name and renamed once checked, so a backup killed
    # half-way never looks like the newest snapshot.
    for leftover in backup_dir.glob("koyracloud-*.db.part*"):
        leftover.unlink(missing_ok=True)
    part = dest.with_name(dest.name + ".part")
    src = sqlite3.connect(str(db_file))
    dst = sqlite3.connect(str(part))
    try:
        with dst:
            src.backup(dst)   # online, consistent snapshot
    finally:
        src.close()
        dst.close()
    check_snapshot(part)
    part.replace(dest)
    backups = sorted(backup_dir.glob("koyracloud-*.db"))
    for old in backups[:-keep] if keep > 0 else []:
        if old == dest:   # the clock went back, so older snapshots sort after it
            continue
        try:
            old.unlink(missing_ok=True)
        except OSError as e:   # the new snapshot is good; this must not fail it
            print(f"[koyra:backup] could not delete old snapshot {old}: {e}", flush=True)
    return dest


def restore(db_file: Path, src: Path) -> None:
    """Overwrite the live DB with a snapshot. Run while the control-plane is
    stopped — copies the snapshot over the DB and drops any stale WAL/SHM
    sidecars so SQLite doesn't replay a half-written log over restored data.

    The live DB is replaced only by a checked, complete copy: a damaged snapshot
    or a full disk raises and leaves it as it was. RuntimeError means the swap
    was done but a sidecar is left."""
    if not src.exists():
        raise FileNotFoundError(src)
    db_file = db_file.resolve()   # swap the real file, not a symlink to it
    if db_file.exists() and src.samefile(db_file):
        # Its recent commits may be in the -wal, which is deleted below.
        raise ValueError(f"{src} is the live database, not a snapshot")
    check_snapshot(src)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    copy = db_file.with_name(db_file.name + ".restoring")
    try:
        shutil.copyfile(src, copy)
        check_snapshot(copy)
        if db_file.exists():
            shutil.copymode(db_file, copy)
        copy.replace(db_file)
    finally:
        copy.unlink(missing_ok=True)
    for sidecar in (db_file.with_name(db_file.name + "-wal"),
                    db_file.with_name(db_file.name + "-shm")):
        try:
            sidecar.unlink(missing_ok=True)
        except OSError as e:
            raise RuntimeError(f"{db_file} was replaced, but {sidecar} could not be deleted "
                               f"({e}). Delete it before you start the control plane") from e


class BackupLoop:
    RETRY_SECONDS = 600   # after a failure, rather than a whole interval later

    def __init__(self, db_file: Path, backup_dir: Path, interval_s: int, keep: int):
        self.db_file = db_file
        self.backup_dir = backup_dir
        self.interval_s = interval_s
        self.keep = keep
        self._stop = threading.Event()
        # Written beside the DB (local disk) after each good backup: the path of
        # that snapshot. Its mtime is the time of the last good backup.
        self.record = db_file.with_name(db_file.name + ".backup-dir")
        # Kept in memory, not read from the directory on each scrape: a dead NFS
        # mount would hang /metrics. The start time stands in until run() has
        # looked for existing snapshots.
        self._since = time.time()
        self.snapshots = 0

    def age_seconds(self) -> int:
        """Seconds since the last good backup, or since start if there is none."""
        return max(0, int(time.time() - self._since))

    def _last_recorded(self) -> Path | None:
        """The last good snapshot, if it was written to this same directory."""
        if not self.record.exists():
            return None
        last = Path(self.record.read_text())
        return last if last.parent == self.backup_dir else None

    def _write_record(self, dest: Path) -> None:
        tmp = self.record.with_name(self.record.name + ".tmp")
        try:
            tmp.write_text(str(dest))
            tmp.replace(self.record)
        except OSError as e:   # the snapshot itself is good
            print(f"[koyra:backup] could not write {self.record}: {e}", flush=True)
            # A stale record would name a snapshot that gets pruned later.
            with contextlib.suppress(OSError):
                self.record.unlink(missing_ok=True)

    def load_existing(self) -> None:
        """Take the age from the last good backup, so restarts while backups
        fail don't keep resetting it."""
        try:
            last = self._last_recorded()
            if last:
                self._since = self.record.stat().st_mtime
            snaps = sorted(self.backup_dir.glob("koyracloud-*.db"))
            self.snapshots = len(snaps)
            if snaps and not last:
                self._since = snaps[-1].stat().st_mtime
        except OSError as e:
            print(f"[koyra:backup] cannot read {self.backup_dir}: {e}", flush=True)

    def tick(self) -> bool:
        try:
            last = self._last_recorded()
            newest = latest_backup(self.backup_dir)
            # A newer snapshot means the recorded one was pruned before the record
            # was updated (a kill in between, or an older release ran for a while).
            if last and not last.exists() and not (newest and newest.name > last.name):
                # Writing now would fill the disk under the mount point and
                # report success for a backup that is lost with this node. Look
                # for that very file: older ones may lie under the mount point.
                self.snapshots = 0
                raise RuntimeError(
                    f"the last snapshot, {last}, is gone; is its disk mounted? If it is, "
                    "that snapshot was deleted, or written while the disk was not "
                    f"mounted: delete {self.record} to start again")
            if not last and newest is None:
                print(f"[koyra:backup] {self.backup_dir} has no snapshots yet; if it "
                      "should, check that its disk is mounted", flush=True)
            dest = backup_once(self.db_file, self.backup_dir, self.keep)
            self._write_record(dest)
            self._since = time.time()
            self.snapshots = len(list(self.backup_dir.glob("koyracloud-*.db")))
        except Exception as e:  # noqa: BLE001 — never let backup kill the loop
            print(f"[koyra:backup] FAILED: {type(e).__name__}: {e}", flush=True)
            return False
        print(f"[koyra:backup] wrote {dest} ({self.snapshots} kept)", flush=True)
        return True

    def _first_wait(self) -> float:
        """Seconds until the next backup is due. A backup at every start would
        let a few restarts push out days of history. 0 (back up now) when the
        last snapshot is missing or damaged, or its time is in the future: then
        the clock is wrong and its age unknown."""
        try:
            last = self._last_recorded()
            if last and self._since <= time.time():
                check_snapshot(last)
                return max(0, self.interval_s - self.age_seconds())
        except (OSError, ValueError) as e:
            print(f"[koyra:backup] last snapshot not usable: {e}", flush=True)
        return 0

    def run(self):
        self.load_existing()
        wait = self._first_wait()
        if wait:
            print(f"[koyra:backup] next backup in {wait // 60} min", flush=True)
            self._stop.wait(wait)
        while not self._stop.is_set():
            ok = self.tick()
            self._stop.wait(self.interval_s if ok
                            else min(self.interval_s, self.RETRY_SECONDS))

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()


def _main(argv: list[str]) -> int:
    db_file = sqlite_file(os.environ.get("DB_URL", ""))
    if db_file is None:
        print("DB_URL is not a sqlite URL; nothing to restore", file=sys.stderr)
        return 2
    bdir = backup_dir_for(db_file, os.environ.get("KOYRA_BACKUP_DIR", ""))
    cmd = argv[0] if argv else "list"

    if cmd == "list":
        snaps = sorted(bdir.glob("koyracloud-*.db"))
        if not snaps:
            print(f"no snapshots in {bdir}")
            return 1
        for s in snaps:
            print(f"{s}  ({s.stat().st_size} bytes)")
        return 0

    if cmd == "restore":
        src = Path(argv[1]) if len(argv) > 1 else latest_backup(bdir)
        if src is None:
            print(f"no snapshots in {bdir}", file=sys.stderr)
            return 1
        try:
            restore(db_file, src)
        except (OSError, ValueError) as e:
            print(f"not restored, {db_file} is unchanged: {e}", file=sys.stderr)
            return 1
        except RuntimeError as e:
            print(e, file=sys.stderr)
            return 1
        print(f"restored {src} -> {db_file}")
        return 0

    print("usage: python -m koyracloud.backup [list|restore [file]]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
