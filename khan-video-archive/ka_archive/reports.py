"""Manifest and checksum generation."""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

from . import config, db, download, index, naming


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# full curriculum manifest
# --------------------------------------------------------------------------

CURRICULUM_COLUMNS = [
    "curriculum_seq", "global_index", "youtube_id", "title", "depth",
    "sort_order", "pk", "topic_path_display", "topic_dir_rel",
    "duration_seconds", "reference_count",
]


def curriculum_manifest(conn, index_result) -> None:
    refs = sorted(index_result.refs, key=lambda r: r.seq)
    counts: dict[str, int] = {}
    for r in refs:
        counts[r.youtube_id] = counts.get(r.youtube_id, 0) + 1

    csv_path = config.METADATA / "curriculum-manifest.csv"
    tmp = csv_path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CURRICULUM_COLUMNS)
        for r in refs:
            w.writerow([
                r.seq, r.global_index, r.youtube_id, r.title, r.depth,
                r.sort_order, r.pk, r.topic_path_display, r.topic_dir_rel,
                r.duration if r.duration is not None else "",
                counts.get(r.youtube_id, 1),
            ])
    tmp.replace(csv_path)

    summary = {
        "generated_utc": _utc(),
        "schema_version": config.INDEX_SCHEMA_VERSION,
        "source_db": str(config.CONTENT_DB),
        "source_db_sha256": db.fingerprint(),
        "curriculum_references": len(refs),
        "unique_videos": len({r.youtube_id for r in refs}),
        "videos_with_multiple_references": sum(1 for c in counts.values() if c > 1),
        "topics": index_result.topic_count,
        "exercises": index_result.exercise_count,
        "top_level_branches": sorted({
            r.topic_path_display.split(" / ")[0] for r in refs
        }),
        "note": (
            "Curriculum references are every video record in the recovered "
            "database; unique videos are distinct YouTube ids. The global "
            "index is assigned per unique id, so reference count > 1 means the "
            "lesson appears in several curriculum locations."
        ),
    }
    p = config.METADATA / "curriculum-manifest.json"
    t = p.with_suffix(".json.tmp")
    t.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    t.replace(p)


# --------------------------------------------------------------------------
# status tables
# --------------------------------------------------------------------------

DOWNLOAD_COLUMNS = [
    "global_index", "youtube_id", "title", "status", "extension", "container",
    "vcodec", "acodec", "width", "height", "duration", "size_bytes", "sha256",
    "verified", "attempts", "out_path", "error_code", "error_reason",
    "updated_utc",
]


def download_status(conn) -> None:
    rows = conn.execute(
        "SELECT * FROM downloads ORDER BY global_index"
    ).fetchall()
    p = config.METADATA / "download-status.csv"
    t = p.with_suffix(".csv.tmp")
    with t.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=DOWNLOAD_COLUMNS)
        w.writeheader()
        for r in rows:
            d = {k: r[k] for k in r.keys() if k in DOWNLOAD_COLUMNS}
            d["extension"] = Path(r["out_path"]).suffix.lstrip(".") if r["out_path"] else ""
            w.writerow({k: ("" if d.get(k) is None else d.get(k))
                        for k in DOWNLOAD_COLUMNS})
    t.replace(p)

    # Terminal problems are reported separately from work that is merely
    # waiting, so "not downloaded yet" is never confused with "missing".
    unavailable = [r for r in rows if r["status"] == "UNAVAILABLE"]
    failed = [r for r in rows if r["status"] == "FAILED"]
    pending = [r for r in rows
               if r["status"] in ("PENDING", "DOWNLOADING")]
    header = ["global_index", "youtube_id", "title", "status",
              "error_code", "error_reason", "attempts", "updated_utc"]

    def _write(name, items):
        p = config.METADATA / name
        t = p.with_suffix(".csv.tmp")
        with t.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            for r in items:
                w.writerow([r["global_index"], r["youtube_id"], r["title"],
                            r["status"], r["error_code"] or "",
                            r["error_reason"] or "", r["attempts"],
                            r["updated_utc"]])
        t.replace(p)

    _write("missing-videos.csv", unavailable + failed)
    _write("unavailable-videos.csv", unavailable)
    _write("pending-videos.csv", pending)


EXPORT_COLUMNS = [
    "global_index", "youtube_id", "status", "method", "export_path",
    "vcodec", "acodec", "pix_fmt", "width", "height", "duration",
    "size_bytes", "sha256", "verified", "error_reason", "updated_utc",
]


def export_status(conn) -> None:
    rows = conn.execute(
        "SELECT e.*, d.title FROM exports e "
        "LEFT JOIN downloads d ON d.youtube_id = e.youtube_id "
        "ORDER BY e.global_index"
    ).fetchall()
    p = config.METADATA / "export-status.csv"
    t = p.with_suffix(".csv.tmp")
    with t.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["global_index", "youtube_id", "title"] + EXPORT_COLUMNS[2:])
        for r in rows:
            w.writerow([
                r["global_index"], r["youtube_id"], r["title"] or "",
                r["status"], r["method"] or "", r["export_path"] or "",
                r["vcodec"] or "", r["acodec"] or "", r["pix_fmt"] or "",
                r["width"] or "", r["height"] or "", r["duration"] or "",
                r["size_bytes"] or "", r["sha256"] or "", r["verified"],
                r["error_reason"] or "", r["updated_utc"],
            ])
    t.replace(p)


# --------------------------------------------------------------------------
# checksums
# --------------------------------------------------------------------------

def sha256sums(conn) -> dict:
    """GNU-style checksums, relative to the archive root."""
    lines = []
    probs = []
    for r in conn.execute(
        "SELECT youtube_id, global_index, out_path, sha256, size_bytes "
        "FROM downloads WHERE verified=1 ORDER BY global_index"
    ).fetchall():
        p = Path(r["out_path"])
        if not p.is_file():
            probs.append({"youtube_id": r["youtube_id"],
                          "problem": "file missing",
                          "path": str(p)})
            continue
        size = p.stat().st_size
        if r["size_bytes"] and size != r["size_bytes"]:
            probs.append({"youtube_id": r["youtube_id"],
                          "problem": "size changed",
                          "expected": r["size_bytes"], "actual": size})
        digest = r["sha256"]
        if not digest:
            digest = download.sha256_file(p)
        rel = p.relative_to(config.MASTER_ARCHIVE)
        lines.append(f"{digest}  ./{rel}")

    p = config.METADATA / "sha256sums.txt"
    t = p.with_suffix(".txt.tmp")
    t.write_text("\n".join(lines) + "\n", encoding="utf-8")
    t.replace(p)
    return {"count": len(lines), "problems": probs}


def verify_checksums(conn) -> list[dict]:
    """Re-hash every canonical file and compare with the recorded digest."""
    bad = []
    for r in conn.execute(
        "SELECT youtube_id, global_index, out_path, sha256 FROM downloads "
        "WHERE verified=1 ORDER BY global_index"
    ).fetchall():
        p = Path(r["out_path"])
        if not p.is_file():
            bad.append({"youtube_id": r["youtube_id"], "problem": "missing"})
            continue
        actual = download.sha256_file(p)
        if r["sha256"] and actual != r["sha256"]:
            bad.append({"youtube_id": r["youtube_id"], "problem": "checksum mismatch",
                        "expected": r["sha256"], "actual": actual})
        info = download.probe_media(p)
        if info is None:
            bad.append({"youtube_id": r["youtube_id"], "problem": "unreadable media"})
    return bad


# --------------------------------------------------------------------------
# human-readable tree
# --------------------------------------------------------------------------

def grammar_tree(scope_refs_all: list[dict], downloads: dict) -> None:
    """ASCII tree of the selected curriculum, annotated with on-disk state."""
    refs = sorted(scope_refs_all, key=lambda r: r["seq"])
    lines = [
        "KHAN ACADEMY — ENGLISH GRAMMAR ARCHIVE TREE",
        f"generated: {_utc()}",
        f"references: {len(refs)}   unique videos: "
        f"{len({r['youtube_id'] for r in refs})}",
        "",
    ]
    last_dirs: list[str] = []
    for r in refs:
        parts = r["topic_dir_rel"].split("/") if r["topic_dir_rel"] else []
        # common prefix with previous
        keep = 0
        while (keep < len(parts) and keep < len(last_dirs)
               and parts[keep] == last_dirs[keep]):
            keep += 1
        for i in range(keep, len(parts)):
            lines.append("    " * i + f"[TOPIC] {parts[i]}/")
        last_dirs = parts

        row = downloads.get(r["youtube_id"])
        if row and row["out_path"]:
            fname = Path(row["out_path"]).name
            mark = "ok"
        else:
            fname = (f"{r['global_index']:05d}_"
                     f"{naming.sanitize(r['title'])}_[{r['youtube_id']}].<ext>")
            mark = "MISSING"
        lines.append("    " * len(parts) + f"[VIDEO] {fname}   ({mark})")

    p = config.METADATA / "english-grammar-tree.txt"
    t = p.with_suffix(".txt.tmp")
    t.write_text("\n".join(lines) + "\n", encoding="utf-8")
    t.replace(p)
