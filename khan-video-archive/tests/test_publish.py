"""Publishing tests: hardlink, symlink, and copy modes.

Run from the repository root:

    python3 -m unittest discover -s tests -v

These tests never touch a real KA Lite content directory.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ka_archive import config, export, upgrade


class PublishBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.content = self.root / "content"
        self.staging = self.root / "exports"
        self.content.mkdir()
        self.staging.mkdir()
        self.staged = self.staging / "abc123DEF45.mp4"
        self.staged.write_bytes(b"not-a-real-mp4-but-a-valid-file")
        self.target = self.content / self.staged.name

        self.patches = [
            mock.patch.object(config, "KALITE_CONTENT", self.content),
            mock.patch.object(config, "EXPORT_STAGING", self.staging),
            mock.patch.object(config, "PUBLISH_HELPER", "direct"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()


class TestPublishOne(PublishBase):
    def test_hardlink_shares_inode_and_keeps_staged_file(self):
        outcome = export.publish_one(self.staged, self.target, mode="hardlink")
        self.assertEqual(outcome, "hardlink")
        self.assertTrue(self.target.is_file())
        self.assertEqual(self.target.stat().st_ino, self.staged.stat().st_ino)
        self.assertTrue(self.staged.is_file())

    def test_symlink_is_relative_and_resolves_inside_content(self):
        outcome = export.publish_one(self.staged, self.target, mode="symlink")
        self.assertEqual(outcome, "symlink")
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(
            os.readlink(self.target),
            os.path.relpath(self.staged, self.content),
        )
        self.assertEqual(self.target.resolve(), self.staged.resolve())

    def test_copy_is_independent(self):
        outcome = export.publish_one(self.staged, self.target, mode="copy")
        self.assertEqual(outcome, "copy")
        self.assertTrue(self.target.is_file())
        self.assertFalse(self.target.is_symlink())
        self.assertNotEqual(self.target.stat().st_ino, self.staged.stat().st_ino)
        self.assertEqual(self.target.read_bytes(), self.staged.read_bytes())

    def test_repeat_publish_is_idempotent(self):
        export.publish_one(self.staged, self.target, mode="hardlink")
        self.assertEqual(
            export.publish_one(self.staged, self.target, mode="hardlink"),
            "exists",
        )

    def test_replaces_an_old_regular_file(self):
        self.target.write_bytes(b"old")
        export.publish_one(self.staged, self.target, mode="hardlink")
        self.assertEqual(self.target.read_bytes(), self.staged.read_bytes())
        self.assertEqual(self.target.stat().st_ino, self.staged.stat().st_ino)


class TestPublishDirectory(PublishBase):
    def test_hardlink_mode_keeps_export_store(self):
        second = self.staging / "zzz999ZZZ99.mp4"
        second.write_bytes(b"second")
        with mock.patch.object(config, "PUBLISH_MODE", "hardlink"):
            result = export.publish(None)
        self.assertEqual(result["published"], 2)
        self.assertEqual(result["mode"], "hardlink")
        self.assertTrue(self.staged.is_file())
        self.assertTrue(second.is_file())
        self.assertEqual(self.target.stat().st_ino, self.staged.stat().st_ino)

    def test_copy_mode_removes_staging_after_publish(self):
        with mock.patch.object(config, "PUBLISH_MODE", "copy"):
            result = export.publish(None)
        self.assertEqual(result["published"], 1)
        self.assertFalse(self.staged.exists())
        self.assertTrue(self.target.is_file())
        self.assertEqual(self.target.read_bytes(), b"not-a-real-mp4-but-a-valid-file")

    def test_dry_run_changes_nothing(self):
        with mock.patch.object(config, "PUBLISH_MODE", "hardlink"):
            result = export.publish(None, dry_run=True)
        self.assertEqual(result["published"], 0)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.staged.is_file())


class TestHardlinkUpgrade(PublishBase):
    def setUp(self):
        super().setUp()
        self.rollback = self.root / "rollback"
        self.rollback.mkdir()
        self.patches.extend([
            mock.patch.object(config, "PUBLISH_MODE", "hardlink"),
            mock.patch.object(config, "ROLLBACK_DIR", self.rollback),
        ])
        self.patches[-2].start()
        self.patches[-1].start()

    def test_swap_keeps_backup_and_shares_new_inode(self):
        ytid = "abc123DEF45"
        staged = self.staging / f"{ytid}.mp4"
        target = self.content / f"{ytid}.mp4"
        staged.write_bytes(b"new")
        target.write_bytes(b"old")

        result = upgrade.swap_in(ytid)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["backed_up"])
        self.assertEqual(target.read_bytes(), b"new")
        self.assertEqual(target.stat().st_ino, staged.stat().st_ino)
        backup = self.rollback / f"{ytid}.mp4"
        self.assertEqual(backup.read_bytes(), b"old")

        upgrade.commit(ytid)
        self.assertFalse(backup.exists())

    def test_rollback_restores_previous_bytes(self):
        ytid = "abc123DEF45"
        staged = self.staging / f"{ytid}.mp4"
        target = self.content / f"{ytid}.mp4"
        staged.write_bytes(b"new")
        target.write_bytes(b"old")

        self.assertTrue(upgrade.swap_in(ytid)["ok"])
        result = upgrade.rollback(ytid)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["restored"])
        self.assertEqual(target.read_bytes(), b"old")


if __name__ == "__main__":
    unittest.main(verbosity=2)
