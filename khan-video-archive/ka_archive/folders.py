"""Migrate existing curriculum folders to numbered, curriculum-ordered names.

Folders become `NN-Topic_Name`, where NN is the topic's 1-based position among
its sibling *topic* nodes ordered by the database's `sort_order` (then `pk` as
a deterministic tie-break).  Numbering restarts inside every parent, so each
directory sorts in the original Khan Academy learning sequence regardless of
operating system or file manager.

Design notes
------------
* The mapping is derived by pairing the frozen index (old `curriculum_dir_rel`)
  with a fresh traversal (new numbered `curriculum_dir_rel`) for the same
  YouTube id / global index.  Video identity is never touched.
* Only directories that actually exist are renamed, deepest first, so a failure
  mid-way leaves a consistent tree and the journal can roll it back.
* Every rename is appended to a JSONL journal with fsync, making the migration
  resumable and reversible.
* The mapping is complete *before* anything moves; unmapped directories,
  target collisions and over-long paths abort the plan.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from . import config, index

EXCLUDE_PARTS = {"metadata", "playlists", ".staging"}


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


@dataclass(frozen=True)
class Rename:
    old_rel: str
    new_rel: str
    media_files: int


def component_map(frozen_meta: dict[int, dict],
                  fresh_meta: dict[int, dict]) -> dict[str, str]:
    """old component path -> new component path, level by level.

    Consistent by construction: a topic's own name depends only on its parent
    and position, so the same old prefix must always map to the same new one.
    """
    mapping: dict[str, str] = {}
    conflicts: list[str] = []
    for idx in sorted(frozen_meta):
        old = (frozen_meta[idx].get("curriculum_dir_rel") or "").strip("/")
        new = (fresh_meta.get(idx, {}).get("curriculum_dir_rel") or "").strip("/")
        if not old or not new:
            continue
        old_parts, new_parts = old.split("/"), new.split("/")
        if len(old_parts) != len(new_parts):
            conflicts.append(f"depth mismatch for {idx}: {old} -> {new}")
            continue
        o = n = ""
        for a, b in zip(old_parts, new_parts):
            o = f"{o}/{a}" if o else a
            n = f"{n}/{b}" if n else b
            prev = mapping.get(o)
            if prev is None:
                mapping[o] = n
            elif prev != n:
                conflicts.append(f"inconsistent mapping for {o}: {prev} vs {n}")
    if conflicts:
        raise SystemExit("folder mapping is inconsistent:\n  " +
                         "\n  ".join(conflicts[:20]))
    return mapping


def existing_dirs(root: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, _ in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        if rel == ".":
            continue
        parts = Path(rel).parts
        if parts and parts[0] in EXCLUDE_PARTS:
            dirnames[:] = []
            continue
        # never descend into excluded trees
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_PARTS]
        out.append(rel)
    return out


PREFIX_RE = re.compile(r"^\d+-")


def target_map(fresh_meta: dict[int, dict]) -> dict[str, str]:
    """old component path -> numbered component path, for every level.

    The old (pre-migration) name is the numbered name with its `NN-` prefix
    stripped.  Deriving the mapping this way makes the operation independent of
    the frozen CSV (which is rewritten during migration) and idempotent: it
    describes the desired end state, so it can be applied to a tree that is
    already partly renamed.
    """
    out: dict[str, str] = {}
    for idx in sorted(fresh_meta):
        new = (fresh_meta[idx].get("curriculum_dir_rel") or "").strip("/")
        if not new:
            continue
        op = np = ""
        for comp in new.split("/"):
            old_comp = PREFIX_RE.sub("", comp)
            op = f"{op}/{old_comp}" if op else old_comp
            np = f"{np}/{comp}" if np else comp
            prev = out.get(op)
            if prev is not None and prev != np:
                raise SystemExit(f"inconsistent folder mapping at {op}: "
                                 f"{prev} vs {np}")
            out[op] = np
    return out


def plan(root: Path | None = None) -> tuple[list[Rename], list[str], dict[str, str]]:
    """Build the complete rename plan for the tree's *current* state.

    Returns (pending renames, problems, full old->new mapping).
    """
    root = Path(root or config.MASTER_ARCHIVE)
    fresh = index.build()
    cmap = target_map(fresh.meta)
    known_new = set(cmap.values())

    problems: list[str] = []
    renames: list[Rename] = []
    targets: dict[str, str] = {}

    dirs = existing_dirs(root)
    unmapped = sorted(
        d for d in dirs
        if "/".join(PREFIX_RE.sub("", c) for c in d.split("/")) not in cmap)
    if unmapped:
        problems.append(f"{len(unmapped)} directory(ies) have no mapping, e.g. "
                        + ", ".join(unmapped[:5]))

    for rel in dirs:
        # Normalise whatever is on disk (old, new, or a partially migrated
        # mixture) to the pre-migration key before looking it up.
        old_rel = "/".join(PREFIX_RE.sub("", c) for c in rel.split("/"))
        target = cmap.get(old_rel)
        if target is None:
            continue                       # already reported as unmapped
        if rel == target:
            continue                       # already in its final place
        media = sum(1 for p in (root / rel).iterdir()
                    if p.is_file() and p.suffix.lower() in config.MEDIA_EXTS)
        renames.append(Rename(rel, target, media))

        # Only a genuine collision if both the source and the target exist.
        src_dir, dst_dir = root / rel, root / target
        if src_dir.exists() and dst_dir.exists():
            problems.append(f"both source and target exist: {rel} -> {target}")
        if target in targets:
            problems.append(f"two sources map to {target}: "
                            f"{targets[target]} and {rel}")
        targets[target] = rel

    # Longest path / component checks.
    for r in renames:
        full = root / r.new_rel
        if len(str(full)) > 4000:
            problems.append(f"path too long: {r.new_rel}")
        for part in r.new_rel.split("/"):
            if len(part.encode()) > 255:
                problems.append(f"component too long ({len(part.encode())}B): {part}")

    renames.sort(key=lambda r: (r.old_rel.count("/"), r.old_rel))
    return renames, problems, cmap


def _media_count(root: Path, rel: str) -> int:
    n = 0
    for p in (root / rel).iterdir():
        if p.is_file() and p.suffix.lower() in config.MEDIA_EXTS:
            n += 1
    return n


def apply(cmap: dict[str, str], root: Path | None = None,
          journal_path: Path | None = None, resume: bool = False,
          dry_run: bool = False) -> dict:
    """Perform the renames level-wise, top-down.

    Each level is renamed *inside its already-correct parent path*.  A flat
    deepest-first sort is not enough: it is only safe if every parent is still
    at its old path when its children are touched, which is exactly the
    assumption that fails when a parent rename lands first.  Recursing by
    parent (old,new) pair makes the operation order-independent: whether a
    directory was renamed by an earlier interrupted run or not, the child is
    located under the current, correct parent path.
    """
    root = Path(root or config.MASTER_ARCHIVE)
    mapping = dict(cmap)
    media: dict[str, int] = {}

    done: set[tuple[str, str]] = set()
    if journal_path and resume and journal_path.is_file():
        for line in journal_path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("status") == "renamed":
                done.add((rec["old_rel"], rec["new_rel"]))
        log(f"resume: {len(done)} rename(s) already journaled")

    fh = None
    if journal_path:
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        fh = journal_path.open("a", encoding="utf-8")

    stats = {"renamed": 0, "skipped": 0, "failed": 0}

    def record(rec: dict) -> None:
        if fh:
            fh.write(json.dumps(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def children_of(old_parent: str) -> list[str]:
        depth = 0 if not old_parent else old_parent.count("/") + 1
        prefix = old_parent + "/" if old_parent else ""
        return sorted(o for o in mapping
                      if o.startswith(prefix) and o.count("/") == depth)

    def walk(old_parent: str, new_parent: str) -> None:
        for old_rel in children_of(old_parent):
            new_rel = mapping[old_rel]
            old_name = old_rel.rsplit("/", 1)[-1]
            new_name = new_rel.rsplit("/", 1)[-1]
            parent_dir = (root / new_parent) if new_parent else root
            src, dst = parent_dir / old_name, parent_dir / new_name
            if not src.exists() and new_parent != old_parent:
                # Dry runs do not move the parent, so fall back to its
                # pre-rename location to keep the report accurate.
                alt = ((root / old_parent) if old_parent else root) / old_name
                if alt.exists():
                    parent_dir, src = alt.parent, alt
                    dst = parent_dir / new_name

            if old_name != new_name:
                if (old_rel, new_rel) in done or (dst.is_dir() and not src.exists()):
                    stats["skipped"] += 1
                elif dst.exists():
                    # rename(2) would silently MERGE into an existing empty
                    # directory; refuse instead of destroying the distinction.
                    stats["failed"] += 1
                    record({"status": "failed", "old_rel": old_rel,
                            "new_rel": new_rel,
                            "error": "target already exists; refusing to merge"})
                    log(f"  REFUSED {old_rel}: target {new_rel} exists")
                    continue
                elif not src.is_dir():
                    stats["skipped"] += 1
                    record({"status": "missing", "old_rel": old_rel,
                            "new_rel": new_rel})
                elif dry_run:
                    stats["renamed"] += 1
                    record({"status": "would-rename", "old_rel": old_rel,
                            "new_rel": new_rel})
                else:
                    try:
                        os.rename(src, dst)
                        pfd = os.open(parent_dir, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            os.fsync(pfd)
                        finally:
                            os.close(pfd)
                        stats["renamed"] += 1
                        record({"status": "renamed", "old_rel": old_rel,
                                "new_rel": new_rel,
                                "media_files": media.get(old_rel, 0),
                                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                    time.gmtime())})
                    except OSError as exc:
                        stats["failed"] += 1
                        record({"status": "failed", "old_rel": old_rel,
                                "new_rel": new_rel, "error": str(exc)})
                        log(f"  FAILED {old_rel}: {exc}")
                        continue          # do not recurse into a failed dir
            walk(old_rel, new_rel)

    try:
        walk("", "")
    finally:
        if fh:
            fh.close()
    return stats


def rollback(journal_path: Path, root: Path | None = None,
             dry_run: bool = False) -> dict:
    """Undo every journaled rename.

    Done by running the *inverse* mapping through the same top-down walk.  A
    naive reverse replay fails: the old parent path does not exist until the
    parent itself has been restored, so reverting a child first would have no
    valid destination.  Walking top-down keeps every parent correct as we go.
    """
    recs = []
    for line in journal_path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("status") == "renamed":
            recs.append(rec)
    if not recs:
        return {"reverted": 0, "missing": 0, "failed": 0}

    inverse: dict[str, str] = {}
    for rec in recs:
        new_rel, old_rel = rec["new_rel"], rec["old_rel"]
        prev = inverse.get(new_rel)
        if prev is not None and prev != old_rel:
            raise SystemExit(f"journal is inconsistent for {new_rel}")
        inverse[new_rel] = old_rel

    stats = apply(inverse, root=root, journal_path=None, dry_run=dry_run)
    return {"reverted": stats["renamed"], "missing": stats["skipped"],
            "failed": stats["failed"]}


# --------------------------------------------------------------------------
# reference updates
# --------------------------------------------------------------------------

def update_state_db(mapping: dict[str, str], db_path: Path | None = None) -> int:
    """Point every recorded out_path at the renamed directory."""
    import sqlite3

    path = db_path or config.STATE_DB
    conn = sqlite3.connect(str(path))
    changed = 0
    try:
        rows = conn.execute(
            "SELECT youtube_id, out_path FROM downloads "
            "WHERE out_path IS NOT NULL AND out_path != ''").fetchall()
        root = str(config.MASTER_ARCHIVE)
        for ytid, out_path in rows:
            if not out_path.startswith(root + "/"):
                continue
            rel = out_path[len(root) + 1:]
            directory, _, name = rel.rpartition("/")
            new_dir = mapping.get(directory)
            if new_dir and new_dir != directory:
                new_path = f"{root}/{new_dir}/{name}"
                conn.execute(
                    "UPDATE downloads SET out_path=? WHERE youtube_id=?",
                    (new_path, ytid))
                changed += 1
        conn.commit()
    finally:
        conn.close()
    return changed


def rewrite_frozen_index(mapping: dict[str, str]) -> int:
    """Rewrite curriculum_dir_rel in the frozen index without touching ids."""
    import csv

    path = index.index_csv_path()
    rows = list(csv.DictReader(path.open(encoding="utf-8", newline="")))
    changed = 0
    for row in rows:
        old = (row.get("curriculum_dir_rel") or "").strip("/")
        new = mapping.get(old)
        if new and new != old:
            row["curriculum_dir_rel"] = new
            changed += 1
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)
    return changed
