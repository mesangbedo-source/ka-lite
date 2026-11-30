"""Select English Grammar content from the authoritative curriculum.

Discovery rule (deliberately narrow):

  * a *topic* whose own title is "Grammar" or ends with ": Grammar" is a
    grammar subject.  Its entire subtree is in scope, because the database
    itself classifies those children as grammar.
  * nothing is included because a title merely mentions a grammatical word,
    is written in English, or lives under a broader Reading/Writing branch.

Everything that was considered and *not* included is written to an
exclusion/review report so the scope decision is auditable rather than
silent.
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import config, db

# --------------------------------------------------------------------------
# discovery rules
# --------------------------------------------------------------------------

def _is_grammar_topic(node: db.Node) -> bool:
    if node.kind != "Topic":
        return False
    t = (node.title or "").strip().lower()
    return t == "grammar" or t.endswith(": grammar") or t.startswith("grammar:")


# Words that would indicate grammar instruction if they appeared in a title
# inside a branch we did NOT select.  Used only to build the review list.
GRAMMAR_HINTS = (
    "grammar", "noun", "pronoun", " verb", "adjective", "adverb",
    "preposition", "conjunction", "interjection", "article", "determiner",
    "tense", "punctuation", "comma", "apostrophe", "semicolon", "colon",
    "capitalization", "syntax", "clause", "subject-verb", "agreement",
    "modifier", "parallel structure", "possessive", "plural", "singular",
)


@dataclass
class Scope:
    topics: list[dict] = field(default_factory=list)          # selected roots
    video_pks: dict[int, str] = field(default_factory=dict)    # video pk -> branch
    refs: list[dict] = field(default_factory=list)             # selected refs
    excluded_topics: list[dict] = field(default_factory=list)
    review: list[dict] = field(default_factory=list)
    outside_candidates: list[dict] = field(default_factory=list)


def _subtree(children: dict, root_pk: int) -> list[db.Node]:
    out: list[db.Node] = []
    stack = [root_pk]
    while stack:
        pk = stack.pop()
        for kid in children.get(pk, []):
            out.append(kid)
            stack.append(kid.pk)
    return out


def discover(items: list[db.Node], index_result) -> Scope:
    by_pk = {n.pk: n for n in items}
    children: dict[int | None, list[db.Node]] = {}
    for n in items:
        children.setdefault(n.parent_id, []).append(n)
    for kids in children.values():
        kids.sort(key=lambda n: (n.sort_order, n.pk))

    # topic path (human readable) for any node
    def path_of(pk: int) -> str:
        chain, seen = [], set()
        cur = by_pk.get(pk)
        while cur is not None and cur.pk not in seen:
            seen.add(cur.pk)
            chain.append(cur.title)
            cur = by_pk.get(cur.parent_id) if cur.parent_id else None
        return " / ".join(reversed(chain))

    grammar_roots = [n for n in items if _is_grammar_topic(n)]
    scope = Scope()

    refs_by_pk = {r.pk: r for r in index_result.refs}

    for root in sorted(grammar_roots, key=lambda n: (n.sort_order, n.pk)):
        nodes = _subtree(children, root.pk)
        videos = [n for n in nodes if n.is_video]
        topics = [n for n in nodes if n.kind == "Topic"]
        scope.topics.append(
            {
                "pk": root.pk,
                "title": root.title,
                "path_display": path_of(root.pk),
                "topic_count": len(topics),
                "video_references": len(videos),
                "unique_videos": len({n.youtube_id for n in videos}),
                "path": root.path,
            }
        )
        label = path_of(root.pk)
        for v in videos:
            scope.video_pks[v.pk] = label
            ref = refs_by_pk.get(v.pk)
            if ref is None:
                continue
            scope.refs.append(
                {
                    "global_index": ref.global_index,
                    "youtube_id": ref.youtube_id,
                    "title": ref.title,
                    "branch": label,
                    "topic_path_display": ref.topic_path_display,
                    "topic_dir_rel": ref.topic_dir_rel,
                    "depth": ref.depth,
                    "seq": ref.seq,
                    "sort_order": ref.sort_order,
                    "pk": ref.pk,
                    "duration_seconds": ref.duration,
                    "db_remote_size": ref.remote_size,
                }
            )

    selected_pks = set()
    for root in grammar_roots:
        selected_pks.add(root.pk)
        for n in _subtree(children, root.pk):
            selected_pks.add(n.pk)

    # --- excluded grammar-adjacent topics -------------------------------
    for n in items:
        if n.kind != "Topic" or n.pk in selected_pks:
            continue
        t = (n.title or "").lower()
        if "grammar" in t or "writing" in t or "reading and writing" in t:
            kids_videos = [k for k in _subtree(children, n.pk) if k.is_video]
            if not kids_videos:
                continue
            scope.excluded_topics.append(
                {
                    "pk": n.pk,
                    "title": n.title,
                    "path_display": path_of(n.pk),
                    "video_references": len(kids_videos),
                    "reason": _exclusion_reason(n.title, path_of(n.pk)),
                }
            )

    # --- videos inside scope that deserve a human look -------------------
    for ref in scope.refs:
        low = ref["title"].lower()
        hits = [p.strip() for p in config.REVIEW_FLAGGED_PATTERNS if p in low]
        if hits:
            scope.review.append(
                {
                    "global_index": ref["global_index"],
                    "youtube_id": ref["youtube_id"],
                    "title": ref["title"],
                    "branch": ref["branch"],
                    "decision": "included",
                    "reason": (
                        "parent topic is the database's own grammar subject "
                        f"({ref['branch']}); flagged for review by pattern "
                        f"{', '.join(hits)}"
                    ),
                }
            )

    # --- grammar-ish titles that were NOT selected ----------------------
    selected_video_pks = set(scope.video_pks)
    for n in items:
        if not n.is_video or n.pk in selected_video_pks:
            continue
        low = (" " + (n.title or "").lower())
        hit = next((h for h in GRAMMAR_HINTS if h in low), None)
        if not hit:
            continue
        scope.outside_candidates.append(
            {
                "youtube_id": n.youtube_id,
                "title": n.title,
                "curriculum_path": path_of(n.parent_id) if n.parent_id else "",
                "hint": hit.strip(),
                "decision": "excluded",
                "reason": "outside every authoritative grammar-subject subtree",
            }
        )

    return scope


def _exclusion_reason(title: str, path: str = "") -> str:
    t = title.lower()
    p = (path or "").lower()
    if "writing: passages" in t:
        return ("essay composition / passage writing, not grammar instruction")
    if "reading and writing practice" in t:
        return ("mixed SAT practice container; only its 'Writing: Grammar' "
                "child was included")
    if "/ math /" in p or "/ science /" in p or "/ economics" in p:
        return ("mathematics/science topic whose title happens to begin with "
                "'Writing'; not language instruction")
    if "writing" in t and "grammar" not in t:
        return "writing/composition topic without grammar classification"
    if "reading" in t:
        return "reading comprehension, not grammar"
    return "not an English grammar subject"


# --------------------------------------------------------------------------
# persistence
# --------------------------------------------------------------------------

SCOPE_COLUMNS = [
    "global_index", "youtube_id", "title", "branch", "topic_path_display",
    "topic_dir_rel", "depth", "seq", "sort_order", "pk", "duration_seconds",
    "db_remote_size",
]


def write_scope(scope: Scope) -> None:
    config.METADATA.mkdir(parents=True, exist_ok=True)

    refs = sorted(scope.refs, key=lambda r: r["seq"])
    tmp = config.METADATA / "english-grammar-videos.csv.tmp"
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=SCOPE_COLUMNS)
        w.writeheader()
        for r in refs:
            w.writerow({k: r.get(k, "") for k in SCOPE_COLUMNS})
    tmp.replace(config.METADATA / "english-grammar-videos.csv")

    summary = {
        "schema_version": config.SELECTION_SCHEMA_VERSION,
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "discovery_rule": (
            "topics whose own title is 'Grammar' or ends with ': Grammar'; "
            "entire subtree included; nothing inferred from title keywords"
        ),
        "grammar_subjects": scope.topics,
        "grammar_subject_count": len(scope.topics),
        "curriculum_references": len(scope.refs),
        "unique_videos": len({r["youtube_id"] for r in scope.refs}),
        "excluded_topics": sorted(
            scope.excluded_topics, key=lambda r: r["path_display"]
        ),
        "review_queue": sorted(scope.review, key=lambda r: r["global_index"]),
        "outside_candidates_count": len(scope.outside_candidates),
    }
    p = config.METADATA / "english-grammar-selection.json"
    t = p.with_suffix(".json.tmp")
    t.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
                 encoding="utf-8")
    t.replace(p)

    # exclusion / review report
    p = config.METADATA / "english-grammar-exclusions.csv"
    t = p.with_suffix(".csv.tmp")
    with t.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["kind", "title", "youtube_id_or_pk", "curriculum_path",
                    "decision", "reason"])
        for r in sorted(scope.excluded_topics, key=lambda r: r["path_display"]):
            w.writerow(["topic", r["title"], r["pk"], r["path_display"],
                        "excluded", r["reason"]])
        for r in sorted(scope.review, key=lambda r: r["global_index"]):
            w.writerow(["video-in-scope", r["title"], r["youtube_id"],
                        r["branch"], r["decision"], r["reason"]])
        for r in sorted(scope.outside_candidates, key=lambda r: r["curriculum_path"]):
            w.writerow(["video-outside-scope", r["title"], r["youtube_id"],
                        r["curriculum_path"], r["decision"], r["reason"]])
    t.replace(p)
