"""Persistent candidate cache for reflink deduplication.

Purpose
-------
Hashing is the dominant cost of a dedupe batch.  A resumed batch used to re-read
every candidate, including files it had already verified and replaced.  This
cache remembers what has been verified and what has been done, so a batch only
pays for genuinely new work.

What is cached
--------------
`file_hash`  one row per (device, inode, size).  A digest is *reused* only when
             the full identity still matches: size, `mtime_ns` **and**
             `ctime_ns`.  `ctime` cannot be set by user space, so any write or
             metadata change invalidates the entry naturally.  An inode that is
             reused for a different file fails the size/mtime/ctime check.

`pair`       the outcome per (keeper, target) pair: replaced / skipped / failed.
             This is what makes "already done" cheap to detect.

`bucket`     completion state per exact file size, together with a fingerprint
             of the bucket's membership.  A bucket is skipped only when its
             fingerprint is unchanged; add or remove a file of that size and the
             fingerprint changes, so the bucket is reconsidered.

`meta`       free-form counters, e.g. total hashes avoided.

Safety rule
-----------
A cached digest is a *hint for grouping only*.  It is never sufficient
authorization to replace a file:

  * the pre-replacement identity check (dev/ino/size/mtime/ctime) still runs and
    aborts on any change;
  * the clone is always re-read and hashed against the expected digest before it
    is published.

So a stale or wrong cached digest can only cause a *skipped* pair (fail safe),
never a wrong replacement.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS file_hash (
    dev       INTEGER NOT NULL,
    ino       INTEGER NOT NULL,
    size      INTEGER NOT NULL,
    mtime_ns  INTEGER NOT NULL,
    ctime_ns  INTEGER NOT NULL,
    digest    TEXT    NOT NULL,
    verified_utc TEXT NOT NULL,
    PRIMARY KEY (dev, ino, size)
);
CREATE INDEX IF NOT EXISTS file_hash_digest ON file_hash(digest);

CREATE TABLE IF NOT EXISTS pair (
    keeper    TEXT NOT NULL,
    target    TEXT NOT NULL,
    digest    TEXT,
    size      INTEGER,
    status    TEXT NOT NULL,
    updated_utc TEXT NOT NULL,
    PRIMARY KEY (keeper, target)
);
CREATE INDEX IF NOT EXISTS pair_target ON pair(target);

CREATE TABLE IF NOT EXISTS bucket (
    size        INTEGER PRIMARY KEY,
    fingerprint TEXT    NOT NULL,
    members     INTEGER NOT NULL,
    state       TEXT    NOT NULL,
    updated_utc TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


def utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def bucket_fingerprint(idents: list[tuple[int, int, int, int, int]]) -> str:
    """Stable fingerprint of a size bucket's membership."""
    h = hashlib.sha256()
    for row in sorted(idents):
        h.update(("%d:%d:%d:%d:%d;" % row).encode())
    return h.hexdigest()


@dataclass
class CacheStats:
    digest_hits: int = 0
    digest_misses: int = 0
    bytes_avoided: int = 0
    buckets_skipped: int = 0
    pairs_known: int = 0

    def as_dict(self) -> dict:
        return {
            "digest_hits": self.digest_hits,
            "digest_misses": self.digest_misses,
            "bytes_not_reread": self.bytes_avoided,
            "gib_not_reread": round(self.bytes_avoided / 1024 ** 3, 2),
            "buckets_skipped_resume": self.buckets_skipped,
            "pairs_already_known": self.pairs_known,
        }


class CandidateCache:
    def __init__(self, path: Path | str | None, readonly: bool = False):
        self.path = Path(path) if path else None
        self.readonly = readonly
        self.stats = CacheStats()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(self.path))
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()
            self.schema_version = 1
            self.set_meta("schema_version", str(self.schema_version))
        else:
            self.conn = None

    # -- digests ---------------------------------------------------------
    def digest_for(self, dev: int, ino: int, size: int,
                   mtime_ns: int, ctime_ns: int) -> str | None:
        if not self.conn:
            return None
        row = self.conn.execute(
            "SELECT digest FROM file_hash WHERE dev=? AND ino=? AND size=? "
            "AND mtime_ns=? AND ctime_ns=?",
            (dev, ino, size, mtime_ns, ctime_ns)).fetchone()
        if row:
            self.stats.digest_hits += 1
            self.stats.bytes_avoided += size
            return row["digest"]
        return None

    def put_digest(self, dev: int, ino: int, size: int, mtime_ns: int,
                   ctime_ns: int, digest: str) -> None:
        if not self.conn or self.readonly:
            return
        self.conn.execute(
            "INSERT INTO file_hash(dev,ino,size,mtime_ns,ctime_ns,digest,"
            "verified_utc) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(dev,ino,size) DO UPDATE SET "
            "mtime_ns=excluded.mtime_ns, ctime_ns=excluded.ctime_ns, "
            "digest=excluded.digest, verified_utc=excluded.verified_utc",
            (dev, ino, size, mtime_ns, ctime_ns, digest, utc()))
        self.stats.digest_misses += 1
        self._pending = getattr(self, "_pending", 0) + 1
        if self._pending >= 200:
            self.conn.commit()
            self._pending = 0

    def bucket_fingerprint(self, idents) -> str:
        """Fingerprint of a size bucket's membership (see bucket_fingerprint)."""
        return bucket_fingerprint(idents)

    # -- pairs -----------------------------------------------------------
    def pair_status(self, keeper: str, target: str) -> str | None:
        if not self.conn:
            return None
        row = self.conn.execute(
            "SELECT status FROM pair WHERE keeper=? AND target=?",
            (keeper, target)).fetchone()
        if row:
            self.stats.pairs_known += 1
            return row["status"]
        return None

    def record_pair(self, keeper: str, target: str, digest: str | None,
                    size: int | None, status: str) -> None:
        if not self.conn or self.readonly:
            return
        self.conn.execute(
            "INSERT INTO pair(keeper,target,digest,size,status,updated_utc) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(keeper,target) DO UPDATE SET "
            "digest=excluded.digest, size=excluded.size, status=excluded.status,"
            " updated_utc=excluded.updated_utc",
            (keeper, target, digest, size, status, utc()))
        self.conn.commit()

    # -- buckets ---------------------------------------------------------
    def bucket_done(self, size: int, fingerprint: str) -> bool:
        if not self.conn:
            return False
        row = self.conn.execute(
            "SELECT fingerprint, state FROM bucket WHERE size=?",
            (size,)).fetchone()
        done = bool(row and row["state"] == "done"
                    and row["fingerprint"] == fingerprint)
        if done:
            self.stats.buckets_skipped += 1
        return done

    def mark_bucket(self, size: int, fingerprint: str, members: int,
                    state: str = "done") -> None:
        if not self.conn or self.readonly:
            return
        self.conn.execute(
            "INSERT INTO bucket(size,fingerprint,members,state,updated_utc) "
            "VALUES(?,?,?,?,?) ON CONFLICT(size) DO UPDATE SET "
            "fingerprint=excluded.fingerprint, members=excluded.members, "
            "state=excluded.state, updated_utc=excluded.updated_utc",
            (size, fingerprint, members, state, utc()))
        self.conn.commit()

    # -- misc ------------------------------------------------------------
    def set_meta(self, k: str, v: str) -> None:
        if not self.conn or self.readonly:
            return
        self.conn.execute(
            "INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET "
            "v=excluded.v", (k, v))
        self.conn.commit()

    def counts(self) -> dict:
        if not self.conn:
            return {}
        out = {}
        for table in ("file_hash", "pair", "bucket"):
            out[table] = self.conn.execute(
                f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
        return out

    def seed_from_journal(self, journal_path: Path) -> int:
        """Import journaled pairs so a resumed run knows them immediately."""
        if not journal_path or not journal_path.is_file():
            return 0
        n = 0
        for line in journal_path.read_text(encoding="utf-8",
                                           errors="replace").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("status") not in ("reflinked", "linked"):
                continue
            if not rec.get("keeper") or not rec.get("target"):
                continue
            if self.pair_status(rec["keeper"], rec["target"]):
                continue
            self.record_pair(rec["keeper"], rec["target"],
                             rec.get("sha256"), rec.get("size"), "replaced")
            n += 1
        return n

    def close(self) -> None:
        if self.conn:
            self.conn.commit()
            self.conn.close()
            self.conn = None
