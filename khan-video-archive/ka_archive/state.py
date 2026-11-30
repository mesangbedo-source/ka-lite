"""Persistent state for downloads and exports.

A single SQLite database under `metadata/` is the source of truth for
resumability.  It is rebuilt from the frozen index on `init`, and every
status transition is recorded so an interrupted run can be restarted
without redownloading verified media or renumbering anything.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS downloads (
    youtube_id      TEXT PRIMARY KEY,
    global_index    INTEGER NOT NULL,
    title           TEXT NOT NULL,
    status          TEXT NOT NULL,          -- PENDING|DOWNLOADING|DOWNLOADED|
                                            -- VERIFIED|PREVIOUSLY_EXISTING|
                                            -- UNAVAILABLE|FAILED
    out_path        TEXT,
    container       TEXT,
    vcodec          TEXT,
    acodec          TEXT,
    width           INTEGER,
    height          INTEGER,
    duration        REAL,
    size_bytes      INTEGER,
    sha256          TEXT,
    verified        INTEGER NOT NULL DEFAULT 0,
    attempts        INTEGER NOT NULL DEFAULT 0,
    error_code      TEXT,
    error_reason    TEXT,
    updated_utc     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exports (
    youtube_id      TEXT PRIMARY KEY,
    global_index    INTEGER NOT NULL,
    status          TEXT NOT NULL,          -- PENDING|EXPORTED|EXPORT_FAILED|REUSED
    src_path        TEXT,
    export_path     TEXT,
    method          TEXT,                   -- copy|hardlink|remux|transcode
    vcodec          TEXT,
    acodec          TEXT,
    pix_fmt         TEXT,
    width           INTEGER,
    height          INTEGER,
    duration        REAL,
    size_bytes      INTEGER,
    sha256          TEXT,
    verified        INTEGER NOT NULL DEFAULT 0,
    error_reason    TEXT,
    updated_utc     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS queue (
    youtube_id      TEXT PRIMARY KEY,
    global_index    INTEGER NOT NULL,
    title           TEXT NOT NULL,
    priority        INTEGER NOT NULL,       -- 1 Mathematics .. 6 Remaining
    subject_group   TEXT NOT NULL,
    branch          TEXT,
    primary_path    TEXT,                   -- original curriculum path
    primary_dir_rel TEXT,
    ref_count       INTEGER NOT NULL DEFAULT 1,
    refs_json       TEXT,                   -- every curriculum reference
    estimate_bytes  INTEGER,
    added_utc       TEXT NOT NULL,
    updated_utc     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS queue_order
    ON queue(priority, global_index);

CREATE TABLE IF NOT EXISTS availability_probe (
    youtube_id  TEXT PRIMARY KEY,
    probe_utc   TEXT NOT NULL,
    available   INTEGER NOT NULL,
    best_height INTEGER,
    best_vcodec TEXT,
    best_acodec TEXT,
    best_tbr    REAL,
    all_heights TEXT,
    note        TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path or config.STATE_DB)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def set_meta(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def get_meta(conn, key: str, default: str | None = None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def register_videos(conn, index_meta: dict[int, dict], scope_refs: list[dict]) -> int:
    """Insert every in-scope video as PENDING, preserving existing rows."""
    added = 0
    seen = set()
    for ref in scope_refs:
        ytid = ref["youtube_id"]
        if ytid in seen:
            continue
        seen.add(ytid)
        cur = conn.execute(
            "SELECT status FROM downloads WHERE youtube_id=?", (ytid,)
        ).fetchone()
        if cur:
            # Never downgrade a finished record.
            conn.execute(
                "UPDATE downloads SET global_index=?, title=? WHERE youtube_id=?",
                (ref["global_index"], ref["title"], ytid),
            )
            continue
        conn.execute(
            "INSERT INTO downloads(youtube_id, global_index, title, status, "
            "updated_utc) VALUES(?,?,?,?,?)",
            (ytid, ref["global_index"], ref["title"], "PENDING", now()),
        )
        added += 1
    conn.commit()
    return added


def update_download(conn, youtube_id: str, **fields) -> None:
    fields["updated_utc"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(
        f"UPDATE downloads SET {cols} WHERE youtube_id=?",
        (*fields.values(), youtube_id),
    )
    conn.commit()


def upsert_queue_entry(conn, entry: dict) -> None:
    """Insert or refresh one queue entry without losing status history."""
    conn.execute(
        """INSERT INTO queue(youtube_id, global_index, title, priority,
                             subject_group, branch, primary_path,
                             primary_dir_rel, ref_count, refs_json,
                             estimate_bytes, added_utc, updated_utc)
           VALUES(:youtube_id, :global_index, :title, :priority,
                  :subject_group, :branch, :primary_path, :primary_dir_rel,
                  :ref_count, :refs_json, :estimate_bytes, :now, :now)
           ON CONFLICT(youtube_id) DO UPDATE SET
               global_index=excluded.global_index,
               title=excluded.title,
               priority=excluded.priority,
               subject_group=excluded.subject_group,
               branch=excluded.branch,
               primary_path=excluded.primary_path,
               primary_dir_rel=excluded.primary_dir_rel,
               ref_count=excluded.ref_count,
               refs_json=excluded.refs_json,
               estimate_bytes=excluded.estimate_bytes,
               updated_utc=excluded.updated_utc""",
        {**entry, "now": now()},
    )


def update_export(conn, youtube_id: str, **fields) -> None:
    fields["updated_utc"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(
        f"UPDATE exports SET {cols} WHERE youtube_id=?",
        (*fields.values(), youtube_id),
    )
    conn.commit()


def ensure_export_row(conn, youtube_id: str, global_index: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO exports(youtube_id, global_index, status, "
        "updated_utc) VALUES(?,?,?,?)",
        (youtube_id, global_index, "PENDING", now()),
    )
    conn.commit()
