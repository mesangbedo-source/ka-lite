"""Command line entry point: `python3 -m ka_archive <command>`."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import (capacity, config, db, download, export, folders, index, naming,
               playlists, priority, queue, reports, runner, select, state,
               upgrade)


# --------------------------------------------------------------------------
# shared helpers
# --------------------------------------------------------------------------

def _load(validate_tree: bool = False):
    conn = db.connect()
    items = db.load_items(conn)
    result = index.build(conn, items)
    scope = select.discover(items, result)
    if validate_tree:
        _check_tree(result)
    return conn, items, result, scope


def _check_tree(result):
    if not config.TREE_FILE.is_file():
        print(f"tree artefact not found: {config.TREE_FILE}")
        return
    artefact = index.parse_tree_file(config.TREE_FILE)
    derived = index.tree_sequence(result)
    if artefact == derived:
        print(f"tree cross-check: OK — {len(derived)} video lines match the "
              f"database traversal exactly (order, depth and title)")
        return
    print(f"tree cross-check: MISMATCH (artefact {len(artefact)} vs "
          f"database {len(derived)})")
    diffs = 0
    for a, d in zip(artefact, derived):
        if a != d:
            print(f"  first difference:\n    artefact: {a}\n    database: {d}")
            diffs += 1
            break
    if not diffs:
        print("  prefixes identical; lengths differ")
    raise SystemExit(2)


def _require_scope(scope):
    if not scope.refs:
        raise SystemExit("no English Grammar videos were discovered")
    return scope


def _row_for(conn, ytid):
    return conn.execute(
        "SELECT * FROM downloads WHERE youtube_id=?", (ytid,)
    ).fetchone()


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_index(args):
    conn, items, result, scope = _load(validate_tree=not args.no_tree_check)
    print(f"database      : {config.CONTENT_DB}")
    print(f"fingerprint   : {db.fingerprint()}")
    print(f"topics        : {result.topic_count}")
    print(f"exercises     : {result.exercise_count}")
    print(f"video records : {len(result.refs)}")
    print(f"unique videos : {len(result.videos)}")
    if result.videos:
        print(f"index range   : 00001 .. "
              f"{max(result.videos.values()):05d}")
    index.write(result, force=args.force)


def cmd_select(args):
    conn, items, result, scope = _load(validate_tree=not args.no_tree_check)
    _require_scope(scope)
    print("grammar subjects discovered:")
    for t in scope.topics:
        print(f"  pk={t['pk']:<6} {t['path_display']}")
        print(f"           topics={t['topic_count']:<4} "
              f"video refs={t['video_references']:<4} "
              f"unique={t['unique_videos']}")
    print(f"references in scope : {len(scope.refs)}")
    print(f"unique videos       : {len({r['youtube_id'] for r in scope.refs})}")
    print(f"excluded topics     : {len(scope.excluded_topics)}")
    print(f"review queue        : {len(scope.review)}")
    print(f"outside candidates  : {len(scope.outside_candidates)}")
    select.write_scope(scope)


def cmd_init(args):
    _, items, result, scope = _load()
    _require_scope(scope)
    index.write(result)
    select.write_scope(scope)
    _, index_meta, _ = index.load_frozen()
    sconn = state.connect()
    added = state.register_videos(sconn, index_meta, scope.refs)
    state.set_meta(sconn, "scope_refs", str(len(scope.refs)))
    state.set_meta(sconn, "scope_unique",
                   str(len({r["youtube_id"] for r in scope.refs})))
    print(f"state database      : {config.STATE_DB}")
    print(f"new PENDING rows    : {added}")
    total = sconn.execute("SELECT COUNT(*) c FROM downloads").fetchone()["c"]
    print(f"rows in state       : {total}")


def cmd_probe(args):
    _, items, result, scope = _load()
    _require_scope(scope)
    conn = state.connect()
    ytids = [r["youtube_id"] for r in sorted(scope.refs, key=lambda r: r["seq"])]
    # unique, first occurrence order
    seen, ordered = set(), []
    for y in ytids:
        if y not in seen:
            seen.add(y)
            ordered.append(y)
    if args.limit:
        ordered = ordered[: args.limit]
    download.probe_availability(conn, ordered, pace=args.pace)
    ok = conn.execute(
        "SELECT COUNT(*) c FROM availability_probe WHERE available=1").fetchone()["c"]
    bad = conn.execute(
        "SELECT COUNT(*) c FROM availability_probe WHERE available=0").fetchone()["c"]
    print(f"available: {ok}   unavailable: {bad}")
    _write_proposed_manifest(conn, scope)


def _write_proposed_manifest(conn, scope):
    import csv

    p = config.METADATA / "proposed-video-manifest.csv"
    probe = {r["youtube_id"]: r for r in conn.execute(
        "SELECT * FROM availability_probe").fetchall()}
    t = p.with_suffix(".csv.tmp")
    with t.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["global_index", "youtube_id", "title", "curriculum_path",
                    "proposed_filename", "url", "available", "best_height",
                    "best_vcodec", "best_acodec", "best_tbr", "all_heights"])
        for r in sorted(scope.refs, key=lambda r: r["seq"]):
            pr = probe.get(r["youtube_id"])
            w.writerow([
                r["global_index"], r["youtube_id"], r["title"],
                r["topic_path_display"],
                naming.media_basename(r["global_index"], r["title"],
                                      r["youtube_id"]) + ".<ext>",
                f"https://www.youtube.com/watch?v={r['youtube_id']}",
                (pr["available"] if pr else ""),
                (pr["best_height"] if pr else ""),
                (pr["best_vcodec"] if pr else ""),
                (pr["best_acodec"] if pr else ""),
                (pr["best_tbr"] if pr else ""),
                (pr["all_heights"] if pr else ""),
            ])
    t.replace(p)
    print(f"proposed manifest: {p}")


def cmd_download(args):
    _, items, result, scope = _load()
    _require_scope(scope)
    conn = state.connect()
    if args.ids:
        wanted = set(args.ids)
    else:
        wanted = None
    rows = conn.execute(
        "SELECT * FROM downloads WHERE status NOT IN ('VERIFIED','PREVIOUSLY_EXISTING') "
        "ORDER BY global_index"
    ).fetchall()
    if wanted:
        rows = [r for r in rows if r["youtube_id"] in wanted]
    if args.limit:
        rows = rows[: args.limit]
    if not rows:
        print("nothing to download; all in-scope videos are already verified")
        return

    print(f"downloading {len(rows)} video(s); quality: best available, "
          f"no resolution cap")
    done = {"VERIFIED": 0, "PREVIOUSLY_EXISTING": 0, "UNAVAILABLE": 0,
            "FAILED": 0}
    bytes_total = 0
    for n, row in enumerate(rows, 1):
        ytid = row["youtube_id"]
        print(f"[{n}/{len(rows)}] {row['global_index']:05d} {ytid} "
              f"{row['title'][:60]}", flush=True)
        out = download.download_one(conn, row, dry_run=args.dry_run)
        done[out.status] = done.get(out.status, 0) + 1
        if out.path and out.path.is_file():
            bytes_total += out.path.stat().st_size
        if out.detail and out.status != "VERIFIED":
            print(f"      -> {out.status}: {out.detail}", flush=True)
        else:
            print(f"      -> {out.status} {out.path.name if out.path else ''}",
                  flush=True)
        time.sleep(args.pace)

    print("\nsummary:", json.dumps(done))
    print(f"bytes: {bytes_total:,}")
    reports.download_status(conn)


def cmd_export(args):
    _, items, result, scope = _load()
    _require_scope(scope)
    conn = state.connect()

    if not args.no_backup:
        info = export.backup_legacy_exports(conn, dry_run=args.dry_run)
        print(f"legacy exports: {info}")

    rows = conn.execute(
        "SELECT * FROM downloads WHERE verified=1 ORDER BY global_index"
    ).fetchall()
    if args.ids:
        wanted = set(args.ids)
        rows = [r for r in rows if r["youtube_id"] in wanted]
    if args.limit:
        rows = rows[: args.limit]
    print(f"exporting {len(rows)} video(s) to {config.KALITE_CONTENT}")

    tally: dict[str, int] = {}
    for n, row in enumerate(rows, 1):
        ytid = row["youtube_id"]
        target = config.KALITE_CONTENT / export.target_name(ytid)
        state.ensure_export_row(conn, ytid, row["global_index"])

        # Keep an older export only when it is genuinely not worse.
        if not args.force and target.is_file():
            existing = download.probe_media(target)
            canonical = download.probe_media(Path(row["out_path"]))
            if (existing and canonical
                    and existing.get("vcodec") == "h264"
                    and export.existing_export_is_better(existing, canonical)):
                state.update_export(
                    conn, ytid, status="REUSED", src_path=row["out_path"],
                    export_path=str(target), method="existing",
                    vcodec=existing["vcodec"], acodec=existing["acodec"],
                    pix_fmt=existing["pix_fmt"], width=existing["width"],
                    height=existing["height"], duration=existing["duration"],
                    size_bytes=existing["size_bytes"],
                    sha256=download.sha256_file(target), verified=1,
                )
                tally["REUSED"] = tally.get("REUSED", 0) + 1
                print(f"[{n}/{len(rows)}] {ytid} reused existing export "
                      f"{existing['width']}x{existing['height']} "
                      f"(not worse than source)", flush=True)
                continue

        out = export.export_one(conn, row, dry_run=args.dry_run)
        tally[out.status] = tally.get(out.status, 0) + 1
        extra = "" if out.status == "EXPORTED" else f"  {out.detail}"
        print(f"[{n}/{len(rows)}] {ytid} {out.status}{extra}", flush=True)

    print("\nsummary:", json.dumps(tally))
    reports.export_status(conn)


def cmd_publish(args):
    if getattr(args, "mode", None):
        config.PUBLISH_MODE = args.mode
    elif getattr(args, "link", False):
        config.PUBLISH_MODE = "hardlink"
    conn = state.connect()
    print(export.publish(conn, dry_run=args.dry_run))
    if not args.dry_run:
        if args.no_scan or not config.KALITE_CONTAINER:
            print("videoscan skipped (set KA_KALITE_CONTAINER to enable)")
        else:
            print(export.scan_kalite())


def cmd_playlists(args):
    conn_db, items, result, cls, grammar, grammar_ids, payload = _load_all()
    _require_scope(grammar)
    conn = state.connect()
    info = playlists.build(conn, grammar.refs)
    subjects = playlists.build_subjects(conn, grammar_ids)
    print(json.dumps({"english_grammar": info, "archive": subjects}, indent=2))


def cmd_reports(args):
    _, items, result, scope = _load()
    _require_scope(scope)
    conn = state.connect()
    reports.curriculum_manifest(conn, result)
    reports.download_status(conn)
    reports.export_status(conn)
    sums = reports.sha256sums(conn)
    drows = {r["youtube_id"]: r for r in conn.execute(
        "SELECT * FROM downloads").fetchall()}
    reports.grammar_tree(scope.refs, drows)
    queue.write_csv(conn, config.METADATA / "download-queue.csv")
    capacity.write_report()
    print(f"curriculum references : {len(result.refs)}")
    print(f"unique videos         : {len(result.videos)}")
    print(f"checksums written     : {sums['count']}")
    if sums["problems"]:
        print(f"checksum problems     : {sums['problems']}")


def cmd_validate(args):
    conn = state.connect()
    bad = reports.verify_checksums(conn)
    print(f"canonical files checked: "
          f"{conn.execute('SELECT COUNT(*) c FROM downloads WHERE verified=1').fetchone()['c']}")
    if bad:
        print("problems:")
        for b in bad:
            print(" ", b)
    else:
        print("all canonical files match their recorded SHA-256 and are readable")

    pub = [r for r in export.verify_published(conn)]
    okc = sum(1 for r in pub if r["ok"])
    print(f"KA Lite exports verified: {okc}/{len(pub)} playable H.264")
    for r in pub:
        if not r["ok"]:
            print("  NOT OK:", r["path"])


def cmd_tidy(args):
    """Relocate stray provenance files and prune empty directories."""
    moved = 0
    info = download.infojson_dir()
    for p in list(config.MASTER_ARCHIVE.rglob("*.info.json")):
        if info in p.parents:
            continue
        dest = info / p.name
        if dest.exists():
            p.unlink()
        else:
            shutil.move(str(p), str(dest))
        moved += 1
    parts = 0
    for p in list(config.MASTER_ARCHIVE.rglob("*.part")):
        p.unlink()
        parts += 1
    pruned = 0
    for d in sorted((x for x in config.MASTER_ARCHIVE.rglob("*")
                     if x.is_dir() and config.METADATA not in x.parents
                     and x != config.METADATA),
                    key=lambda x: -len(x.parts)):
        if d == config.PLAYLISTS or d in config.PLAYLISTS.parents:
            continue
        try:
            d.rmdir()
            pruned += 1
        except OSError:
            pass
    print(f"info-json relocated: {moved}   .part removed: {parts}   "
          f"empty dirs pruned: {pruned}")


def cmd_folders(args):
    """Number curriculum folders NN-Topic in original curriculum order."""
    journal = Path(args.journal) if args.journal else (
        config.METADATA / "folder-renumber-journal.jsonl")

    if args.rollback:
        stats = folders.rollback(journal, dry_run=args.dry_run)
        print(json.dumps(stats, indent=2))
        if not args.dry_run and stats["reverted"]:
            conn = state.connect()
            _regen_after_rename(conn)
            print("references regenerated")
        return 0

    renames, problems, cmap = folders.plan()
    print(f"planned directory renames: {len(renames)}")
    print(f"media files affected     : {sum(r.media_files for r in renames)}")
    for r in renames[:args.show] if args.show else renames[:12]:
        print(f"  {r.old_rel}\n   -> {r.new_rel}")
    if len(renames) > 12 and not args.show:
        print(f"  ... {len(renames) - 12} more")

    if problems:
        print("\nPROBLEMS (nothing will be changed):")
        for p_ in problems[:40]:
            print("  -", p_)
        return 2
    if args.dry_run:
        print("\ndry run: no changes made")
        return 0

    stats = folders.apply(cmap, journal_path=journal, resume=args.resume)
    print(json.dumps(stats, indent=2))

    db_changed = folders.update_state_db(cmap)
    idx_changed = folders.rewrite_frozen_index(cmap)
    print(f"state out_path updated   : {db_changed}")
    print(f"frozen index paths update: {idx_changed}")

    conn = state.connect()
    _regen_after_rename(conn)
    print(f"journal: {journal}")
    return 0


def _regen_after_rename(conn):
    """Regenerate every derived artefact so no stale path survives."""
    _, items, result, cls, grammar, grammar_ids, payload = _load_all()
    select.write_scope(grammar)
    reports.download_status(conn)
    reports.export_status(conn)
    reports.curriculum_manifest(conn, result)
    info = playlists.build(conn, grammar.refs)
    subjects = playlists.build_subjects(conn, grammar_ids)
    reports.sha256sums(conn)
    drows = {r["youtube_id"]: r for r in conn.execute(
        "SELECT * FROM downloads").fetchall()}
    reports.grammar_tree(grammar.refs, drows)
    queue.write_csv(conn, config.METADATA / "download-queue.csv")
    capacity.write_report()
    return info, subjects


def cmd_tree(args):
    _load(validate_tree=True)



# --------------------------------------------------------------------------
# archive-wide operations (multi-subject mission)
# --------------------------------------------------------------------------

def _load_all():
    """Frozen index + full-curriculum classification, no renumbering."""
    conn = db.connect()
    items = db.load_items(conn)
    result = index.build(conn, items)
    frozen, meta, payload = index.load_frozen()
    if result.videos != frozen:
        raise SystemExit(
            "refusing to continue: a fresh traversal does not match the frozen "
            "global index. Investigate before downloading anything.")
    cls = priority.build(items, result)
    grammar = select.discover(items, result)
    grammar_ids = {r["youtube_id"] for r in grammar.refs}
    return conn, items, result, cls, grammar, grammar_ids, payload


def cmd_audit(args):
    conn, items, result, cls, grammar, grammar_ids, payload = _load_all()
    sconn = state.connect()

    print("GLOBAL INDEX")
    print(f"  references          : {len(result.refs)}")
    print(f"  unique videos       : {len(result.videos)}")
    print(f"  index range         : 00001 .. {max(result.videos.values()):05d}")
    print(f"  frozen count        : {payload['count']}")
    print(f"  matches traversal   : yes (no renumbering needed)")

    print("\nENGLISH GRAMMAR (must be complete; never redownloaded)")
    print(f"  references          : {len(grammar.refs)}")
    print(f"  unique videos       : {len(grammar_ids)}")
    st = {r["status"]: r["c"] for r in sconn.execute(
        "SELECT status, COUNT(*) c FROM downloads WHERE youtube_id IN ({}) "
        "GROUP BY status".format(",".join("?" * len(grammar_ids))),
        list(grammar_ids))}
    print(f"  status              : {st}")
    pending = sconn.execute(
        "SELECT COUNT(*) c FROM downloads WHERE status='PENDING' AND youtube_id IN "
        "({})".format(",".join("?" * len(grammar_ids))), list(grammar_ids)
    ).fetchone()["c"]
    print(f"  pending (would download again): {pending}")
    if pending:
        raise SystemExit("grammar videos are queued for download; refusing")

    print("\nSUBJECT PRIORITY (unique videos)")
    counts = priority.counts(cls)
    for name in priority.PRIORITY_ORDER:
        print(f"  P{priority.PRIORITY_RANK[name]} {name:<22}: {counts[name]:>5}")
    print(f"  {'total':<25}: {sum(counts.values()):>5}")
    print(f"  africa topic matches  : {counts[priority.AFRICA]}")
    print(f"  africa title-only (excluded from scope): "
          f"{len(priority.africa_candidates_by_title(items, result))}")

    a = capacity.archive_stats()
    k = capacity.kalite_stats()
    print("\nSTORAGE")
    print(f"  master archive {a.free_gib:.1f} GiB free, reserve {a.reserve_gib:.1f} GiB "
          f"-> {'OK' if a.ok else 'BELOW RESERVE'}")
    print(f"  KA Lite        {k.free_gib:.1f} GiB free, reserve {k.reserve_gib:.1f} GiB "
          f"-> {'OK' if k.ok else 'BELOW RESERVE'}")


def cmd_capacity(args):
    if args.set_archive_reserve_gib is not None or args.set_kalite_reserve_gib is not None:
        saved = capacity.save_settings(
            archive_reserve_gib=args.set_archive_reserve_gib,
            kalite_reserve_gib=args.set_kalite_reserve_gib)
        print(f"saved reserve decision: {saved}\n")
    txt, js = capacity.write_report()
    print(capacity.format_report())
    print(f"\nwritten: {txt}\nwritten: {js}")
    ok, why = capacity.can_start_next(None)
    print(f"\nnext download allowed: {'yes' if ok else 'NO'} — {why}")
    return 0 if ok else runner.EXIT_STORAGE


def cmd_queue(args):
    conn, items, result, cls, grammar, grammar_ids, payload = _load_all()
    sconn = state.connect()
    summary = queue.build(sconn, result)
    n = queue.write_csv(sconn, config.METADATA / "download-queue.csv")
    print(json.dumps(summary.as_dict(), indent=2))
    print(f"queue rows written: {n} -> {config.METADATA / 'download-queue.csv'}")
    runnable = queue.runnable(sconn)
    print(f"runnable now: {len(runnable)}   deferred (unavailable): "
          f"{len(queue.deferred(sconn))}   exports pending: "
          f"{queue.export_pending(sconn)}")
    if runnable:
        head = runnable[0]
        print(f"next up: P{head['priority']} {head['subject_group']} "
              f"{head['global_index']:05d} {head['youtube_id']} {head['title'][:50]}")


def cmd_run(args):
    runner.setup_logging(foreground=not args.quiet)
    res = runner.run(
        priorities=args.priorities,
        limit=args.limit,
        do_export=not args.no_export,
        foreground=not args.quiet,
        pace=args.pace,
        max_hours=args.max_hours,
        archive_reserve_gib=args.archive_reserve_gib,
        kalite_reserve_gib=args.kalite_reserve_gib,
    )
    print(json.dumps(res.as_dict(), indent=2))
    return res.exit_code


def cmd_status(args):
    print(json.dumps(runner.status(), indent=2))


def cmd_upgrade(args):
    """Re-evaluate and, where justified, replace KA Lite exports in place."""
    conn, items, result, cls, grammar, grammar_ids, payload = _load_all()
    sconn = state.connect()
    rows = sconn.execute(
        "SELECT * FROM downloads WHERE verified=1 ORDER BY global_index").fetchall()
    if args.ids:
        wanted = set(args.ids)
        rows = [r for r in rows if r["youtube_id"] in wanted]
    if args.limit:
        rows = rows[: args.limit]

    tally = {"replaced": 0, "retained": 0, "exported": 0, "failed": 0}
    records = []
    for r in rows:
        ytid = r["youtube_id"]
        src = download.probe_media(Path(r["out_path"]))
        target = config.KALITE_CONTENT / export.target_name(ytid)
        existing = download.probe_media(target) if target.is_file() else None
        if src is None:
            tally["failed"] += 1
            continue
        verdict = upgrade.evaluate(src, existing)
        rec = {"youtube_id": ytid, "global_index": r["global_index"],
               "title": r["title"], **verdict.as_dict()}
        if verdict.decision == "retain":
            tally["retained"] += 1
            records.append(rec)
            continue
        if args.dry_run:
            records.append(rec)
            continue
        out = export.export_one(sconn, r)
        if out.status != "EXPORTED":
            tally["failed"] += 1
            rec["result"] = "export_failed"
            records.append(rec)
            continue
        swap = upgrade.upgrade_from_staged(
            sconn, ytid, r["global_index"],
            simulate_verify_failure=args.simulate_verify_failure)
        rec["result"] = swap.get("result")
        rec["swap_reason"] = swap.get("reason")
        if swap.get("result") == "replaced":
            tally["replaced"] += 1
        elif swap.get("result") == "rolled_back":
            tally["failed"] += 1
        records.append(rec)

    out = config.METADATA / "quality-upgrade-report.json"
    out.write_text(json.dumps({"generated_utc": state.now(),
                               "tally": tally, "records": records},
                              indent=2) + "\n", encoding="utf-8")
    import csv as _csv
    csv_path = config.METADATA / "quality-upgrade-report.csv"
    cols = ["global_index", "youtube_id", "title", "decision", "reason",
            "existing_height", "source_height", "existing_kbps", "source_kbps",
            "result", "swap_reason"]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        w = _csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for rec in records:
            w.writerow(rec)
    print(json.dumps(tally, indent=2))
    print(f"reports: {out} and {csv_path}")
    return 0 if tally["failed"] == 0 else 1


# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(prog="ka_archive", description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("index", help="build and freeze the global video index")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-tree-check", action="store_true")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("select", help="select English Grammar and write reports")
    p.add_argument("--no-tree-check", action="store_true")
    p.set_defaults(func=cmd_select)

    p = sub.add_parser("init", help="initialise the persistent state database")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("probe", help="check availability without downloading")
    p.add_argument("--limit", type=int)
    p.add_argument("--pace", type=float, default=2.0)
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("download", help="download canonical media")
    p.add_argument("--limit", type=int)
    p.add_argument("--ids", nargs="*")
    p.add_argument("--pace", type=float, default=1.0)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_download)

    p = sub.add_parser("export", help="produce KA Lite H.264/AAC MP4 exports")
    p.add_argument("--limit", type=int)
    p.add_argument("--ids", nargs="*")
    p.add_argument("--no-backup", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser(
        "publish",
        help="publish exports into content (copy, hardlink, or symlink)",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--link",
        action="store_true",
        help="hardlink staged exports into content (same filesystem)",
    )
    p.add_argument(
        "--mode",
        choices=("copy", "hardlink", "symlink"),
        help="override KA_PUBLISH_MODE for this run",
    )
    p.add_argument("--no-scan", action="store_true",
                   help="do not run KA Lite's videoscan after publishing")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("playlists", help="generate M3U8 playlists")
    p.set_defaults(func=cmd_playlists)

    p = sub.add_parser("reports", help="regenerate manifests and checksums")
    p.set_defaults(func=cmd_reports)

    p = sub.add_parser("validate", help="re-verify checksums and exports")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("tidy", help="relocate provenance files, prune empties")
    p.set_defaults(func=cmd_tidy)

    p = sub.add_parser("audit", help="audit index, grammar and subject priority")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("capacity", help="storage capacity report and stop check")
    p.add_argument("--archive-reserve-gib", type=float,
                   help="use this reserve for this invocation only")
    p.add_argument("--kalite-reserve-gib", type=float)
    p.add_argument("--set-archive-reserve-gib", type=float,
                   help="persist an owner reserve decision to metadata/")
    p.add_argument("--set-kalite-reserve-gib", type=float)
    p.set_defaults(func=cmd_capacity)

    p = sub.add_parser("queue", help="build/refresh the priority download queue")
    p.set_defaults(func=cmd_queue)

    p = sub.add_parser("run", help="run the resumable archive worker")
    p.add_argument("--priorities", nargs="*", type=int,
                   help="priority numbers to process (1-6)")
    p.add_argument("--limit", type=int)
    p.add_argument("--pace", type=float, default=1.0)
    p.add_argument("--max-hours", type=float)
    p.add_argument("--no-export", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--archive-reserve-gib", type=float)
    p.add_argument("--kalite-reserve-gib", type=float)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("status", help="worker and queue status")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("upgrade", help="evaluate/replace KA Lite exports")
    p.add_argument("--ids", nargs="*")
    p.add_argument("--limit", type=int)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--simulate-verify-failure", action="store_true",
                   help="test the rollback path deliberately")
    p.set_defaults(func=cmd_upgrade)

    p = sub.add_parser("folders", help="number curriculum folders NN-Topic")
    p.add_argument("--dry-run", action="store_true", help="plan only (default)")
    p.add_argument("--apply", dest="dry_run", action="store_false")
    p.add_argument("--rollback", action="store_true")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--journal", default=None)
    p.add_argument("--show", type=int, default=0,
                   help="print this many planned renames")
    p.set_defaults(func=cmd_folders, dry_run=True)

    p = sub.add_parser("tree", help="cross-check the recovered tree artefact")
    p.set_defaults(func=cmd_tree)

    args = ap.parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
