"""Global, deterministic video indexing.

The five-digit global index is assigned by a depth-first traversal of the
recovered curriculum, visiting siblings in the database's own ``sort_order``
(with ``pk`` as a deterministic tie-break).  Each *unique YouTube id* takes
its index at its first curriculum occurrence, so a video that is cross-listed
into several topics keeps one identity for ever.

The mapping is written once and then frozen: the on-disk artefacts record a
schema version, the source database SHA-256, the generation method and a
UTC timestamp so later runs can prove they are reusing the same numbering.
"""
from __future__ import annotations

import csv
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import config, db, naming


@dataclass
class Ref:
    """One curriculum occurrence of a video."""
    global_index: int
    youtube_id: str
    title: str
    topic_pk_chain: tuple[int, ...]
    topic_path_display: str      # "Arts and humanities / Grammar / ..."
    topic_dir_rel: str           # "Arts_and_humanities/Grammar/..."
    depth: int
    sort_order: float
    pk: int
    seq: int          # 1-based depth-first visit order = curriculum sequence
    duration: float | None
    remote_size: int


@dataclass
class IndexResult:
    videos: dict[str, int]                 # youtube_id -> global_index
    meta: dict[int, dict]                  # global_index -> row dict
    refs: list[Ref] = field(default_factory=list)
    topic_count: int = 0
    exercise_count: int = 0


def _children_map(items: list[db.Node]) -> tuple[dict, dict]:
    by_pk = {n.pk: n for n in items}
    children: dict[int | None, list[db.Node]] = {}
    for n in items:
        children.setdefault(n.parent_id, []).append(n)
    for kids in children.values():
        kids.sort(key=lambda n: (n.sort_order, n.pk))
    return by_pk, children


def folder_width(count: int) -> int:
    """Zero-padding for sibling numbering: 2 digits, wider only when needed.

    Two digits cover up to 99 siblings; a parent with 100+ children gets a
    consistent wider width for *all* of its children so they still sort
    lexicographically in curriculum order.
    """
    return max(2, len(str(count)))


def _assign_folder_names(children: dict, root_pk: int) -> dict[int, str]:
    """Curriculum-ordered, numbered folder name for every topic node.

    Children are already sorted by (sort_order, pk), so the ordinal is the
    original Khan Academy learning sequence - never alphabetical, never
    filesystem creation order.  Numbering restarts inside every parent.
    """
    names: dict[int, str] = {}
    stack = [root_pk]
    while stack:
        parent_pk = stack.pop()
        kids = children.get(parent_pk, [])
        # Only Topic children are directories; exercises and videos are not.
        topics = [k for k in kids if k.kind == "Topic"]
        safe = naming.uniquify(
            [naming.folder_name(k.title, config.FOLDER_MAX_BYTES) for k in topics]
        )
        width = folder_width(len(topics))
        for position, (node, folder) in enumerate(zip(topics, safe), start=1):
            names[node.pk] = f"{position:0{width}d}-{folder}"
            stack.append(node.pk)
    return names


def build(conn=None, items: list[db.Node] | None = None) -> IndexResult:
    owns_conn = conn is None
    conn = conn or db.connect()
    try:
        items = items if items is not None else db.load_items(conn)
    finally:
        if owns_conn:
            conn.close()

    by_pk, children = _children_map(items)

    roots = [n for n in items if n.parent_id is None]
    if len(roots) != 1:
        raise SystemExit(
            f"expected exactly one curriculum root, found {len(roots)}: "
            f"{[r.title for r in roots]}"
        )
    root = roots[0]
    if root.title != config.ROOT_TOPIC_TITLE:
        # Not fatal, but worth knowing if the recovery changes shape.
        print(f"warning: root topic is '{root.title}' "
              f"(expected '{config.ROOT_TOPIC_TITLE}')")

    folder_names = _assign_folder_names(children, root.pk)

    videos: dict[str, int] = {}
    meta: dict[int, dict] = {}
    refs: list[Ref] = []
    counters = {"topic": 0, "exercise": 0, "video": 0}
    seq = 0

    def walk(node: db.Node, chain: list[db.Node]):
        nonlocal seq
        if node.is_video:
            counters["video"] += 1
            seq += 1
            ytid = node.youtube_id
            idx = videos.get(ytid)
            if idx is None:
                idx = len(videos) + 1
                videos[ytid] = idx
                meta[idx] = {
                    "global_index": idx,
                    "youtube_id": ytid,
                    "title": node.title,
                    "slug": node.slug,
                    "duration_seconds": node.duration,
                    "db_remote_size": node.remote_size,
                    "first_pk": node.pk,
                    "curriculum_path_display": " / ".join(n.title for n in chain),
                    "curriculum_dir_rel": "/".join(
                        folder_names[n.pk] for n in chain if n.pk in folder_names
                    ),
                }
            refs.append(
                Ref(
                    global_index=idx,
                    youtube_id=ytid,
                    title=node.title,
                    topic_pk_chain=tuple(n.pk for n in chain),
                    topic_path_display=" / ".join(n.title for n in chain),
                    topic_dir_rel="/".join(
                        folder_names[n.pk] for n in chain if n.pk in folder_names
                    ),
                    depth=len(chain),
                    sort_order=node.sort_order,
                    pk=node.pk,
                    seq=seq,
                    duration=node.duration,
                    remote_size=node.remote_size,
                )
            )
            return

        if node is not root:
            if node.kind == "Exercise":
                counters["exercise"] += 1
            else:
                counters["topic"] += 1

        next_chain = chain if node is root else chain + [node]
        for kid in children.get(node.pk, []):
            walk(kid, next_chain)

    walk(root, [])

    return IndexResult(
        videos=videos,
        meta=meta,
        refs=refs,
        topic_count=counters["topic"],
        exercise_count=counters["exercise"],
    )


# --------------------------------------------------------------------------
# persistence
# --------------------------------------------------------------------------

INDEX_CSV_COLUMNS = [
    "global_index",
    "youtube_id",
    "title",
    "slug",
    "duration_seconds",
    "db_remote_size",
    "first_pk",
    "curriculum_path_display",
    "curriculum_dir_rel",
    "reference_count",
]


def index_csv_path() -> Path:
    return config.METADATA / "global-video-index.csv"


def mapping_path() -> Path:
    return config.METADATA / "global-video-index.json"


def write(result: IndexResult, force: bool = False) -> None:
    """Persist the frozen mapping.  Refuses to silently renumber."""
    config.METADATA.mkdir(parents=True, exist_ok=True)
    fp = db.fingerprint()
    csv_path = index_csv_path()
    map_path = mapping_path()

    if map_path.exists() and not force:
        existing = json.loads(map_path.read_text(encoding="utf-8"))
        if existing.get("source_db_sha256") != fp:
            raise SystemExit(
                "refusing to regenerate: an index already exists for a "
                f"different database fingerprint\n  existing: "
                f"{existing.get('source_db_sha256')}\n  current : {fp}\n"
                "Re-run with --force only after deciding how to preserve the "
                "already-published numbering."
            )
        if existing.get("count") != len(result.videos):
            raise SystemExit(
                "refusing to regenerate: existing index has "
                f"{existing.get('count')} videos, new traversal found "
                f"{len(result.videos)}"
            )
        print(f"index already frozen at {map_path} "
              f"({existing['count']} videos, db {fp[:12]}…); leaving as-is")
        return

    ref_counts: dict[str, int] = {}
    for ref in result.refs:
        ref_counts[ref.youtube_id] = ref_counts.get(ref.youtube_id, 0) + 1

    tmp = csv_path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=INDEX_CSV_COLUMNS)
        w.writeheader()
        for idx in sorted(result.meta):
            row = dict(result.meta[idx])
            row["reference_count"] = ref_counts.get(row["youtube_id"], 1)
            w.writerow({k: row.get(k, "") for k in INDEX_CSV_COLUMNS})
    os.replace(tmp, csv_path)

    payload = {
        "schema_version": config.INDEX_SCHEMA_VERSION,
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_db": str(config.CONTENT_DB),
        "source_db_sha256": fp,
        "generation_method": (
            "depth-first traversal of the recovered curriculum rooted at the "
            "single parentless topic; siblings visited in ascending "
            "(sort_order, pk); a five-digit index is assigned to each unique "
            "youtube_id at its first curriculum occurrence and never reused"
        ),
        "ordering": "sort_order, then pk (deterministic tie-break)",
        "count": len(result.videos),
        "index_min": min(result.videos.values()) if result.videos else None,
        "index_max": max(result.videos.values()) if result.videos else None,
        "curriculum_references": len(result.refs),
        "topics": result.topic_count,
        "exercises": result.exercise_count,
        "index_width": 5,
    }
    tmp = map_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    os.replace(tmp, map_path)
    print(f"wrote {csv_path} ({len(result.meta)} videos) and {map_path}")


def load_frozen() -> tuple[dict[str, int], dict[int, dict], dict]:
    """Read the frozen mapping back without trusting in-memory state."""
    map_path = mapping_path()
    csv_path = index_csv_path()
    if not map_path.exists() or not csv_path.exists():
        raise SystemExit("no frozen index found; run `index` first")
    payload = json.loads(map_path.read_text(encoding="utf-8"))
    videos: dict[str, int] = {}
    meta: dict[int, dict] = {}
    with csv_path.open(encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            idx = int(row["global_index"])
            videos[row["youtube_id"]] = idx
            meta[idx] = row
    if len(videos) != payload["count"]:
        raise SystemExit(
            f"frozen index is inconsistent: json says {payload['count']} "
            f"videos, csv has {len(videos)}"
        )
    return videos, meta, payload


# --------------------------------------------------------------------------
# cross-validation against the recovered tree artefact
# --------------------------------------------------------------------------

def parse_tree_file(path: Path) -> list[tuple[int, str, str]]:
    """Extract (depth, title, youtube_id) in file order from the tree dump."""
    import re

    line_re = re.compile(r"^((?:│   |    )*)(?:├── |└── )(.*)$")
    vid_re = re.compile(r"^(.*?)\s+\[([A-Za-z0-9_-]{11})\.mp4\]$")
    out: list[tuple[int, str, str]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            m = line_re.match(line)
            if not m:
                continue
            depth = len(m.group(1)) // 4
            body = m.group(2)
            if "[VIDEO]" not in body:
                continue
            title = body.split("[VIDEO]", 1)[1].strip()
            vm = vid_re.match(title)
            if not vm:
                raise SystemExit(f"unparseable video line: {line!r}")
            out.append((depth, vm.group(1).strip(), vm.group(2)))
    return out


def tree_sequence(result: IndexResult) -> list[tuple[int, str, str]]:
    """The same shape, derived from the database traversal."""
    return [(r.depth, r.title.strip(), r.youtube_id) for r in result.refs]
