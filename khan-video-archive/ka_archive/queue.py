"""Persistent, priority-aware download queue.

The queue is derived from the frozen global index plus the subject
classification, so it is reproducible and cannot drift: rebuilding it never
renumbers a video and never loses a status.  Live acquisition state lives in
`downloads`/`exports` and is joined at query time.

Ordering is `(priority, global_index)`: the mission's subject priority first,
then the curriculum's own sequence.  Because the global index is shared across
subjects, execution order never influences identity.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from . import capacity, priority, state

# Statuses that mean "no further work is required for acquisition".
DONE_STATUSES = ("VERIFIED", "PREVIOUSLY_EXISTING")
# Statuses that must never be retried automatically.
TERMINAL_STATUSES = ("UNAVAILABLE",)

COLUMNS = [
    "priority", "subject_group", "global_index", "youtube_id", "title",
    "status", "availability", "ref_count", "container", "resolution",
    "vcodec", "acodec", "size_bytes", "integrity", "export_status",
    "out_path", "primary_path", "estimate_bytes", "error_reason",
]


@dataclass
class QueueSummary:
    total: int
    by_group: dict
    by_status: dict
    newly_pending: int
    bytes_on_disk: int

    def as_dict(self) -> dict:
        return {
            "total_unique_videos": self.total,
            "by_subject_group": self.by_group,
            "by_status": self.by_status,
            "bytes_on_disk": self.bytes_on_disk,
        }


def _refs_by_video(index_result) -> dict[str, list[dict]]:
    """Group every curriculum reference by YouTube id, in curriculum order."""
    out: dict[str, list[dict]] = {}
    for ref in sorted(index_result.refs, key=lambda r: r.seq):
        out.setdefault(ref.youtube_id, []).append({
            "global_index": ref.global_index,
            "seq": ref.seq,
            "path": ref.topic_path_display,
            "dir_rel": ref.topic_dir_rel,
            "depth": ref.depth,
            "sort_order": ref.sort_order,
            "pk": ref.pk,
            "title": ref.title,
        })
    return out


def build(conn, index_result) -> QueueSummary:
    """(Re)build the queue table from the frozen index.  Idempotent."""
    refs = _refs_by_video(index_result)
    cls = priority.build([], index_result)

    # Ensure a downloads row exists for every indexed video.
    newly_pending = 0
    for ytid, idx in index_result.videos.items():
        exists = conn.execute(
            "SELECT 1 FROM downloads WHERE youtube_id=?", (ytid,)
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO downloads(youtube_id, global_index, title, "
                "status, updated_utc) VALUES(?,?,?,?,?)",
                (ytid, idx, "\n".join(
                    r["title"] for r in refs[ytid][:1]), "PENDING", state.now()),
            )
            newly_pending += 1
    conn.commit()

    for ytid, entries in refs.items():
        c = cls[ytid]
        first = entries[0]
        state.upsert_queue_entry(conn, {
            "youtube_id": ytid,
            "global_index": first["global_index"],
            "title": first["title"],
            "priority": c.priority,
            "subject_group": c.group,
            "branch": c.branch,
            "primary_path": first["path"],
            "primary_dir_rel": first["dir_rel"],
            "ref_count": len(entries),
            "refs_json": json.dumps(entries, ensure_ascii=False),
            "estimate_bytes": capacity.estimate_need(
                (index_result.meta.get(first["global_index"]) or {})
                .get("db_remote_size")),
        })
    conn.commit()

    by_group = {g: 0 for g in priority.PRIORITY_ORDER}
    for row in conn.execute("SELECT subject_group, COUNT(*) c FROM queue "
                            "GROUP BY subject_group"):
        by_group[row["subject_group"]] = row["c"]
    by_status = {row["status"]: row["c"] for row in conn.execute(
        "SELECT status, COUNT(*) c FROM downloads GROUP BY status")}
    total_bytes = conn.execute(
        "SELECT COALESCE(SUM(size_bytes),0) s FROM downloads WHERE verified=1"
    ).fetchone()["s"]

    return QueueSummary(
        total=conn.execute("SELECT COUNT(*) c FROM queue").fetchone()["c"],
        by_group=by_group,
        by_status=by_status,
        newly_pending=newly_pending,
        bytes_on_disk=total_bytes,
    )


STATUS_SQL = """
SELECT q.priority, q.subject_group, q.global_index, q.youtube_id, q.title,
       d.status,
       COALESCE(p.available, '')                          AS availability,
       q.ref_count,
       COALESCE(d.container, '')                          AS container,
       CASE WHEN d.width IS NOT NULL
            THEN d.width || 'x' || d.height ELSE '' END   AS resolution,
       COALESCE(d.vcodec, '')                             AS vcodec,
       COALESCE(d.acodec, '')                             AS acodec,
       COALESCE(d.size_bytes, '')                         AS size_bytes,
       CASE WHEN d.verified = 1 THEN 'validated' ELSE '' END AS integrity,
       COALESCE(e.status, '')                             AS export_status,
       COALESCE(d.out_path, '')                           AS out_path,
       q.primary_path,
       q.estimate_bytes,
       COALESCE(d.error_reason, '')                       AS error_reason
FROM queue q
JOIN downloads d ON d.youtube_id = q.youtube_id
LEFT JOIN exports e ON e.youtube_id = q.youtube_id
LEFT JOIN availability_probe p ON p.youtube_id = q.youtube_id
"""


def runnable(conn, priorities: list[int] | None = None,
             limit: int | None = None) -> list:
    """Entries that still need acquisition, in priority then index order."""
    sql = STATUS_SQL + (
        " WHERE d.status NOT IN ({})".format(
            ",".join("?" * len(DONE_STATUSES + TERMINAL_STATUSES)))
    )
    params: list = list(DONE_STATUSES + TERMINAL_STATUSES)
    if priorities:
        sql += " AND q.priority IN ({})".format(",".join("?" * len(priorities)))
        params.extend(priorities)
    sql += " ORDER BY q.priority, q.global_index"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def deferred(conn) -> list:
    """Entries that are neither done nor runnable (unavailable/terminal)."""
    sql = STATUS_SQL + " WHERE d.status IN ({}) ORDER BY q.priority, q.global_index".format(
        ",".join("?" * len(TERMINAL_STATUSES)))
    return conn.execute(sql, list(TERMINAL_STATUSES)).fetchall()


def export_pending(conn) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM downloads d "
        "LEFT JOIN exports e ON e.youtube_id = d.youtube_id "
        "WHERE d.verified = 1 AND (e.status IS NULL OR e.status NOT IN "
        "('EXPORTED','REUSED'))"
    ).fetchone()["c"]


def write_csv(conn, path) -> int:
    import csv

    rows = conn.execute(STATUS_SQL + " ORDER BY q.priority, q.global_index").fetchall()
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(COLUMNS)
        for r in rows:
            w.writerow([r[c] if r[c] is not None else "" for c in COLUMNS])
    tmp.replace(path)
    return len(rows)
