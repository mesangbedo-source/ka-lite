"""Subject priority classification.

The recovered curriculum is the only authority for what a video is about.  A
video is assigned the *highest* priority of any topic that contains it, so a
lesson cross-listed into both Mathematics and Test prep counts as Mathematics.

Priority tiers (mission order):

  1  Mathematics
  2  Science (including computing / engineering)
  3  Africa
  4  College admissions
  5  Test preparation
  6  Remaining curriculum

Nothing here is inferred from a video title.  Titles are used only to build the
review report, never to classify.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import db

MATH = "Mathematics"
SCIENCE = "Science"
AFRICA = "Africa"
COLLEGE = "College Admissions"
TESTPREP = "Test Preparation"
REMAINING = "Remaining Curriculum"

PRIORITY_ORDER = [MATH, SCIENCE, AFRICA, COLLEGE, TESTPREP, REMAINING]
PRIORITY_RANK = {name: i + 1 for i, name in enumerate(PRIORITY_ORDER)}

# Top-level curriculum branch -> priority group.
BRANCH_MAP = {
    "Math": MATH,
    "Science": SCIENCE,
    # Computing is a separate top-level branch in the recovered curriculum;
    # the mission explicitly places computing-related science under Science.
    "Computing": SCIENCE,
    "College admissions": COLLEGE,
    "Test prep": TESTPREP,
    # Everything else falls through to Remaining Curriculum.
    "Arts and humanities": REMAINING,
    "Partner content": REMAINING,
    "Economics and finance": REMAINING,
    "KA Educator": REMAINING,
}

# A topic segment counts as Africa-focused only if it names Africa and does not
# enumerate other world regions.  This keeps a broad survey topic such as
# "Asia, Africa, Europe, Latin America and the Middle East" out of the Africa
# bucket, as the mission requires.
AFRICA_OTHER_REGIONS = ("asia", "europe", "latin america", "middle east")


def is_africa_segment(title: str) -> bool:
    low = (title or "").lower()
    if "africa" not in low:
        return False
    return not any(other in low for other in AFRICA_OTHER_REGIONS)


def top_level_branch(topic_path_display: str) -> str:
    """First component of a ' / '-joined curriculum path."""
    return (topic_path_display or "").split(" / ")[0].strip()


@dataclass
class Classification:
    youtube_id: str
    priority: int
    group: str
    branch: str
    africa_paths: list[str] = field(default_factory=list)
    all_groups: list[str] = field(default_factory=list)


def classify_path(display_path: str) -> str:
    """Priority group for one curriculum path."""
    branch = top_level_branch(display_path)
    if any(is_africa_segment(seg) for seg in (display_path or "").split(" / ")):
        return AFRICA
    return BRANCH_MAP.get(branch, REMAINING)


def build(items: list[db.Node], index_result) -> dict[str, Classification]:
    """One classification per unique YouTube id, using its best occurrence."""
    out: dict[str, Classification] = {}
    for ref in index_result.refs:
        ytid = ref.youtube_id
        group = classify_path(ref.topic_path_display)
        branch = top_level_branch(ref.topic_path_display)
        cur = out.get(ytid)
        if cur is None:
            out[ytid] = Classification(
                youtube_id=ytid,
                priority=PRIORITY_RANK[group],
                group=group,
                branch=branch,
                africa_paths=([ref.topic_path_display] if group == AFRICA else []),
                all_groups=[group],
            )
            continue
        if group not in cur.all_groups:
            cur.all_groups.append(group)
        if group == AFRICA and ref.topic_path_display not in cur.africa_paths:
            cur.africa_paths.append(ref.topic_path_display)
        # Highest priority wins.
        if PRIORITY_RANK[group] < cur.priority:
            cur.priority = PRIORITY_RANK[group]
            cur.group = group
            cur.branch = branch
    return out


def counts(cls: dict[str, Classification]) -> dict[str, int]:
    out = {name: 0 for name in PRIORITY_ORDER}
    for c in cls.values():
        out[c.group] += 1
    return out


def africa_candidates_by_title(items: list[db.Node], index_result) -> list[dict]:
    """Africa mentions in titles that the topic hierarchy does *not* classify.

    Reported for human review only; never downloaded on this basis.
    """
    africa_ids = set()
    for ref in index_result.refs:
        if classify_path(ref.topic_path_display) == AFRICA:
            africa_ids.add(ref.youtube_id)
    out = []
    seen = set()
    for ref in index_result.refs:
        ytid = ref.youtube_id
        if ytid in africa_ids or ytid in seen:
            continue
        if "africa" in (ref.title or "").lower():
            seen.add(ytid)
            out.append({
                "youtube_id": ytid,
                "title": ref.title,
                "curriculum_path": ref.topic_path_display,
                "decision": "excluded",
                "reason": "title mentions Africa but the topic hierarchy does "
                          "not classify it as Africa-focused content",
            })
    return out
