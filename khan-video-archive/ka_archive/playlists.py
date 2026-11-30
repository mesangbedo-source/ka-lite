"""Extended M3U8 playlist generation.

Playlists are written with UTF-8, relative media paths and the curriculum's
own sequence.  Only files that exist on disk and pass ffprobe are listed;
missing lessons go into a separate expected-content report instead of being
silently implied by a gap.
"""
from __future__ import annotations

from pathlib import Path

from . import config, naming


def _rel(target: Path, start: Path) -> str:
    import os

    return os.path.relpath(str(target), start=str(start))


def _parse_extinf(duration) -> str:
    try:
        d = float(duration) if duration not in (None, "") else -1.0
    except (TypeError, ValueError):
        d = -1.0
    return f"{int(round(d))}" if d > 0 else "-1"


def write_playlist(path: Path, entries: list[dict], header: str) -> int:
    lines = ["#EXTM3U", f"# {header}", ""]
    count = 0
    for e in entries:
        lines.append(f"#EXTINF:{_parse_extinf(e.get('duration'))},{e['title']}")
        lines.append(e["relpath"])
        count += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)
    return count


def build(conn, scope_refs_all: list[dict]) -> dict:
    """`scope_refs_all` is the full selected reference list, curriculum order.

    Entries are resolved against the state database so only verified media is
    listed.
    """
    config.PLAYLISTS.mkdir(parents=True, exist_ok=True)

    rows = {
        r["youtube_id"]: r
        for r in conn.execute(
            "SELECT youtube_id, global_index, title, status, out_path, "
            "verified, duration FROM downloads WHERE verified=1"
        ).fetchall()
    }

    entries: list[dict] = []
    missing: list[dict] = []
    for ref in sorted(scope_refs_all, key=lambda r: r["seq"]):
        ytid = ref["youtube_id"]
        row = rows.get(ytid)
        media = Path(row["out_path"]) if row and row["out_path"] else None
        if media is None or not media.is_file():
            missing.append(ref)
            continue
        entries.append({
            "youtube_id": ytid,
            "global_index": ref["global_index"],
            "title": ref["title"],
            "duration": row["duration"] or ref.get("duration_seconds"),
            "media": media,
            "dir_rel": ref["topic_dir_rel"],
            "seq": ref["seq"],
            "branch": ref["branch"],
            "topic_path_display": ref["topic_path_display"],
        })

    written: dict[str, int] = {}

    # 1. everything, in curriculum order
    all_entries = [
        {**e, "relpath": _rel(e["media"], config.PLAYLISTS)} for e in entries
    ]
    written["english-grammar-all.m3u8"] = write_playlist(
        config.PLAYLISTS / "english-grammar-all.m3u8", all_entries,
        "English Grammar - complete Khan Academy collection, curriculum order",
    )

    # 2. one playlist per grammar subject branch
    branches: dict[str, list[dict]] = {}
    for e in entries:
        branches.setdefault(e["branch"], []).append(e)
    for branch, items in branches.items():
        safe = naming.sanitize(branch.replace(" / ", "__"), 120)
        items_sorted = sorted(items, key=lambda x: x["seq"])
        written[f"branch__{safe}.m3u8"] = write_playlist(
            config.PLAYLISTS / f"branch__{safe}.m3u8",
            [{**e, "relpath": _rel(e["media"], config.PLAYLISTS)}
             for e in items_sorted],
            f"English Grammar branch: {branch}",
        )

    # 3. one playlist per curriculum topic that actually holds videos
    topics: dict[str, list[dict]] = {}
    for e in entries:
        topics.setdefault(e["dir_rel"], []).append(e)
    for dir_rel, items in topics.items():
        safe = naming.sanitize(dir_rel.replace("/", "__"), 200)
        items_sorted = sorted(items, key=lambda x: x["seq"])
        written[f"topic__{safe}.m3u8"] = write_playlist(
            config.PLAYLISTS / f"topic__{safe}.m3u8",
            [{**e, "relpath": _rel(e["media"], config.PLAYLISTS)}
             for e in items_sorted],
            f"Khan Academy English Grammar topic: "
            f"{items_sorted[0]['topic_path_display']}",
        )

    # 4. an explicit report of lessons that are not playable
    report = config.METADATA / "expected-content-missing.txt"
    tmp = report.with_suffix(".txt.tmp")
    lines = [
        "English Grammar lessons that are NOT present as playable media.",
        f"missing: {len(missing)} of {len(scope_refs_all)} curriculum references",
        "",
    ]
    for ref in sorted(missing, key=lambda r: r["seq"]):
        lines.append(
            f"{ref['global_index']:05d}  {ref['youtube_id']}  {ref['title']}\n"
            f"        {ref['topic_path_display']}"
        )
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(report)

    # Remove topic playlists for directories that no longer exist (e.g. after
    # a folder-renumber migration), so no playlist keeps dangling paths.
    stale = []
    for existing in config.PLAYLISTS.glob("topic__*.m3u8"):
        if existing.name not in written:
            existing.unlink()
            stale.append(existing.name)

    return {
        "playlists": written,
        "total_playlists": len(written),
        "playable_entries": len(entries),
        "all_playlist_entries": len(all_entries),
        "missing": len(missing),
        "stale_removed": stale,
    }


# --------------------------------------------------------------------------
# subject-level playlists (whole archive, independent of KA Lite)
# --------------------------------------------------------------------------

SUBJECT_FILES = {
    "Mathematics": "Mathematics.m3u8",
    "Science": "Science.m3u8",
    "Africa": "Africa.m3u8",
    "College Admissions": "College_Admissions.m3u8",
    "Test Preparation": "Test_Preparation.m3u8",
    "Remaining Curriculum": "Remaining_Curriculum.m3u8",
}


def build_subjects(conn, grammar_ids: set[str] | None = None) -> dict:
    """All_Videos, one playlist per priority subject, and topic playlists.

    Only media that exists on disk and was validated is listed, so a playlist
    is never a promise the archive cannot keep.
    """
    config.PLAYLISTS.mkdir(parents=True, exist_ok=True)

    rows = conn.execute(
        "SELECT q.subject_group, q.global_index, q.youtube_id, q.title, "
        "q.primary_path, d.out_path, d.duration "
        "FROM queue q JOIN downloads d ON d.youtube_id = q.youtube_id "
        "WHERE d.verified = 1 AND d.out_path IS NOT NULL "
        "ORDER BY q.global_index"
    ).fetchall()

    entries = []
    for r in rows:
        media = Path(r["out_path"])
        if not media.is_file():
            continue
        entries.append({
            "group": r["subject_group"],
            "global_index": r["global_index"],
            "youtube_id": r["youtube_id"],
            "title": r["title"],
            "duration": r["duration"],
            "media": media,
            "dir_rel": media.parent.relative_to(config.MASTER_ARCHIVE).as_posix(),
        })

    written: dict[str, int] = {}

    # Everything, in curriculum (global index) order.
    written["All_Videos.m3u8"] = write_playlist(
        config.PLAYLISTS / "All_Videos.m3u8",
        [{**e, "relpath": _rel(e["media"], config.PLAYLISTS)} for e in entries],
        "All verified Khan Academy videos in this archive, curriculum order",
    )

    # One per priority subject.
    by_group: dict[str, list[dict]] = {}
    for e in entries:
        by_group.setdefault(e["group"], []).append(e)
    for group, filename in SUBJECT_FILES.items():
        items = by_group.get(group, [])
        written[filename] = write_playlist(
            config.PLAYLISTS / filename,
            [{**e, "relpath": _rel(e["media"], config.PLAYLISTS)}
             for e in items],
            f"Khan Academy — {group} ({len(items)} verified lesson(s))",
        )

    # English Grammar explicitly, for continuity with the first mission.
    if grammar_ids:
        g = [e for e in entries if e["youtube_id"] in grammar_ids]
        written["English_Grammar.m3u8"] = write_playlist(
            config.PLAYLISTS / "English_Grammar.m3u8",
            [{**e, "relpath": _rel(e["media"], config.PLAYLISTS)} for e in g],
            f"Khan Academy — English Grammar ({len(g)} verified lesson(s))",
        )

    # One per curriculum topic directory.
    by_dir: dict[str, list[dict]] = {}
    for e in entries:
        by_dir.setdefault(e["dir_rel"], []).append(e)
    for dir_rel, items in by_dir.items():
        safe = naming.sanitize(dir_rel.replace("/", "__"), 200)
        written[f"topic__{safe}.m3u8"] = write_playlist(
            config.PLAYLISTS / f"topic__{safe}.m3u8",
            [{**e, "relpath": _rel(e["media"], config.PLAYLISTS)}
             for e in items],
            f"Khan Academy topic: {dir_rel.replace('/', ' / ')}",
        )

    stale = []
    for existing in config.PLAYLISTS.glob("topic__*.m3u8"):
        if existing.name not in written:
            existing.unlink()
            stale.append(existing.name)

    return {
        "written": written,
        "total_playlists": len(written),
        "total_entries": len(entries),
        "by_subject": {g: len(v) for g, v in by_group.items()},
        "empty_subjects": [g for g in SUBJECT_FILES if g not in by_group],
        "stale_removed": stale,
    }
