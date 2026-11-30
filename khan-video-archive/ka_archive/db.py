"""Read-only access to the recovered KA Lite curriculum database.

The database is opened with SQLite's ``mode=ro&immutable=1`` URI so a bug
in the archival pipeline can never mutate the authoritative source.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import config


def connect(path: Path | None = None) -> sqlite3.Connection:
    db = Path(path or config.CONTENT_DB)
    if not db.is_file():
        raise SystemExit(f"content database not found: {db}")
    uri = f"file:{db}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def fingerprint(path: Path | None = None) -> str:
    """SHA-256 of the source database, used to pin the frozen index."""
    db = Path(path or config.CONTENT_DB)
    h = hashlib.sha256()
    with db.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Node:
    pk: int
    title: str
    kind: str
    parent_id: int | None
    sort_order: float
    slug: str
    youtube_id: str
    path: str
    duration: float | None
    remote_size: int
    extra_fields: dict = field(default_factory=dict)

    @property
    def is_video(self) -> bool:
        return self.kind == "Video"


def _parse_duration(extra_json: str | None) -> float | None:
    if not extra_json:
        return None
    try:
        extra = json.loads(extra_json)
    except (ValueError, TypeError):
        return None
    dur = extra.get("duration")
    if isinstance(dur, (int, float)):
        return float(dur)
    return None


def load_items(conn: sqlite3.Connection) -> list[Node]:
    rows = conn.execute(
        "SELECT pk, title, kind, parent_id, sort_order, slug, youtube_id,"
        " path, remote_size, extra_fields FROM item"
    ).fetchall()
    items: list[Node] = []
    for r in rows:
        extra = {}
        if r["extra_fields"]:
            try:
                extra = json.loads(r["extra_fields"]) or {}
            except (ValueError, TypeError):
                extra = {}
        items.append(
            Node(
                pk=r["pk"],
                title=r["title"],
                kind=r["kind"],
                parent_id=r["parent_id"],
                sort_order=float(r["sort_order"] or 0.0),
                slug=r["slug"] or "",
                youtube_id=(r["youtube_id"] or "").strip(),
                path=r["path"] or "",
                duration=_parse_duration(r["extra_fields"]),
                remote_size=int(r["remote_size"] or 0),
                extra_fields=extra,
            )
        )
    return items
