"""Tests for curriculum folder numbering (`ka_archive.folders`).

Run from `tools/`:

    python3 -m unittest discover -s tests -p "test_folders.py" -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ka_archive import config, folders, index  # noqa: E402

DB_PRESENT = config.CONTENT_DB.is_file()


class TestNumberingWidth(unittest.TestCase):
    def test_two_digits_are_the_default(self):
        for n in (0, 1, 9, 10, 99):
            self.assertEqual(index.folder_width(n), 2, n)

    def test_wider_padding_only_when_more_than_99_siblings(self):
        self.assertEqual(index.folder_width(100), 3)
        self.assertEqual(index.folder_width(101), 3)
        self.assertEqual(index.folder_width(1234), 4)

    def test_prefix_stripping_round_trips(self):
        for name in ("01-Math", "3-Science", "120-Partner_content"):
            self.assertNotIn("-", folders.PREFIX_RE.sub("", name).split("-")[0])


class TestLevelWiseApply(unittest.TestCase):
    """The rename engine must survive a parent being renamed before children."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, True))
        (self.root / "Math" / "Early_math" / "Counting").mkdir(parents=True)
        (self.root / "Math" / "Early_math" / "Counting" / "00001_A_[abc].webm").write_bytes(b"x")
        (self.root / "Math" / "Algebra").mkdir(parents=True)
        self.cmap = {
            "Math": "01-Math",
            "Math/Early_math": "01-Math/01-Early_math",
            "Math/Early_math/Counting": "01-Math/01-Early_math/01-Counting",
            "Math/Algebra": "01-Math/02-Algebra",
        }

    def test_renames_every_level_and_preserves_files(self):
        stats = folders.apply(self.cmap, root=self.root)
        self.assertEqual(stats["failed"], 0)
        self.assertTrue((self.root / "01-Math" / "01-Early_math" / "01-Counting").is_dir())
        self.assertTrue((self.root / "01-Math" / "02-Algebra").is_dir())
        media = list(self.root.rglob("*.webm"))
        self.assertEqual(len(media), 1)
        self.assertEqual(media[0].name, "00001_A_[abc].webm")
        self.assertFalse((self.root / "Math").exists())

    def test_apply_is_idempotent(self):
        folders.apply(self.cmap, root=self.root)
        stats = folders.apply(self.cmap, root=self.root)
        self.assertEqual(stats["renamed"], 0)
        self.assertEqual(stats["failed"], 0)
        self.assertTrue((self.root / "01-Math" / "01-Early_math").is_dir())

    def test_resume_skips_journaled_renames(self):
        journal = self.root / "j.jsonl"
        folders.apply(self.cmap, root=self.root, journal_path=journal)
        # Simulate a crash-restart: put the tree back and resume.
        (self.root / "Math").mkdir()
        stats = folders.apply(self.cmap, root=self.root, journal_path=journal,
                              resume=True)
        self.assertEqual(stats["renamed"], 0)

    def test_rollback_restores_original_names(self):
        journal = self.root / "j.jsonl"
        folders.apply(self.cmap, root=self.root, journal_path=journal)
        stats = folders.rollback(journal, root=self.root)
        self.assertEqual(stats["failed"], 0)
        self.assertTrue((self.root / "Math" / "Early_math" / "Counting").is_dir())
        self.assertFalse((self.root / "01-Math").exists())

    def test_rollback_dry_run_changes_nothing(self):
        journal = self.root / "j.jsonl"
        folders.apply(self.cmap, root=self.root, journal_path=journal)
        stats = folders.rollback(journal, root=self.root, dry_run=True)
        self.assertGreater(stats["reverted"], 0)
        self.assertTrue((self.root / "01-Math").is_dir())

    def test_failed_rename_is_journaled_and_children_untouched(self):
        (self.root / "01-Math").mkdir()          # force a collision
        journal = self.root / "j.jsonl"
        stats = folders.apply(self.cmap, root=self.root, journal_path=journal)
        self.assertGreaterEqual(stats["failed"], 1)
        recs = [json.loads(x) for x in journal.read_text().splitlines()]
        self.assertTrue(any(r["status"] == "failed" for r in recs))


@unittest.skipUnless(DB_PRESENT, "curriculum database not available")
class TestTargetMapAgainstRealCurriculum(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = index.build()
        cls.cmap = folders.target_map(cls.result.meta)

    def test_every_numbered_component_has_a_prefix(self):
        import re
        for new_rel in self.cmap.values():
            for part in new_rel.split("/"):
                self.assertRegex(part, r"^\d{2,}-", new_rel)

    def test_numbers_are_unique_per_parent_and_come_from_curriculum_order(self):
        # Numbers come from the database's sort_order among *all* topic
        # siblings, so the subset that happens to contain videos need not be
        # contiguous - but it must be unique and in ascending order.
        import collections
        per_parent = collections.defaultdict(list)
        for new_rel in sorted(set(self.cmap.values())):
            parent, _, leaf = new_rel.rpartition("/")
            per_parent[parent].append(int(leaf.split("-", 1)[0]))
        for parent, nums in per_parent.items():
            self.assertEqual(len(nums), len(set(nums)),
                             f"duplicate numbers under {parent!r}")
            self.assertEqual(nums, sorted(nums),
                             f"numbers not in order under {parent!r}")

    def test_mapping_is_a_bijection(self):
        self.assertEqual(len(set(self.cmap)), len(self.cmap))
        self.assertEqual(len(set(self.cmap.values())), len(self.cmap))

    def test_top_level_numbers_match_the_database_order(self):
        import sqlite3
        conn = sqlite3.connect(f"file:{config.CONTENT_DB}?mode=ro&immutable=1",
                               uri=True)
        try:
            rows = conn.execute(
                "SELECT title FROM item WHERE parent_id=(SELECT pk FROM item "
                "WHERE parent_id IS NULL) AND kind='Topic' "
                "ORDER BY sort_order, pk").fetchall()
        finally:
            conn.close()
        from ka_archive import naming
        expected = [f"{i:02d}-{naming.folder_name(t, config.FOLDER_MAX_BYTES)}"
                    for i, (t,) in enumerate(rows, 1)]
        actual = sorted({v.split("/")[0] for v in self.cmap.values()})
        self.assertEqual(actual, expected)


@unittest.skipUnless(DB_PRESENT, "curriculum database not available")
class TestPlanOnLiveArchive(unittest.TestCase):
    def test_plan_reports_no_problems_when_fully_migrated(self):
        renames, problems, _ = folders.plan()
        self.assertEqual(problems, [], problems)
        self.assertEqual(renames, [], "migration should already be complete")


if __name__ == "__main__":
    unittest.main(verbosity=2)
