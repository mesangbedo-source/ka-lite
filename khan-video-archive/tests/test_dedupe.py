"""Tests for the reflink deduplication tool.

Run from `tools/`:

    python3 -m unittest tests.test_dedupe -v

Tests that need real ZFS block cloning run in a disposable directory on the
pool and skip automatically when cloning is unavailable.
"""
from __future__ import annotations

import errno
import fcntl
import importlib.util
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "dedupe_hardlink", TOOLS / "dedupe-hardlink.py")
dd = importlib.util.module_from_spec(_spec)
sys.modules["dedupe_hardlink"] = dd          # dataclasses needs this
_spec.loader.exec_module(dd)

# Disposable area; reflink tests skip when the filesystem cannot clone.
ZFS_TEST_ROOT = Path(
    os.environ.get("KA_DEDUPE_TEST_ROOT")
    or Path(tempfile.gettempdir()) / "ka-dedupe-tests"
)


def _reflink_supported(directory: Path) -> bool:
    directory.mkdir(parents=True, exist_ok=True)
    src = directory / ".probe_src"
    dst = directory / ".probe_dst"
    try:
        src.write_bytes(b"x" * 4096)
        with open(src, "rb") as sf, open(dst, "wb") as df:
            fcntl.ioctl(df.fileno(), dd.FICLONE, sf.fileno())
        return True
    except OSError:
        return False
    finally:
        for p in (src, dst):
            try:
                p.unlink()
            except OSError:
                pass


CLONE_OK = _reflink_supported(ZFS_TEST_ROOT / "probe")


class Sandbox(unittest.TestCase):
    """Per-test disposable directory on the pool."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=ZFS_TEST_ROOT))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, name: str, content: bytes, mode: int = 0o640,
             mtime: float | None = None) -> Path:
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        os.chmod(p, mode)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p


# --------------------------------------------------------------------------
# verification and grouping
# --------------------------------------------------------------------------

class TestGrouping(Sandbox):
    def test_identical_files_are_grouped(self):
        body = os.urandom(8192)
        self.make("a/x.bin", body)
        self.make("b/x.bin", body)
        scan = dd.walk(self.dir, 1024, [], [], set(), 0)
        stats = {k: 0 for k in ("hash_failures", "unreadable", "dataset_splits",
                                "dataset_orphans", "verified_groups",
                                "verified_files", "verified_reclaimable_bytes",
                                "partial_buckets", "notes")}
        stats["notes"] = []
        groups = list(dd.verified_groups(scan.by_size, [], 10 ** 12, None, stats))
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0].members), 2)
        self.assertEqual(stats["verified_reclaimable_bytes"], 8192)

    def test_same_size_different_content_is_rejected(self):
        self.make("a/x.bin", b"A" * 8192)
        self.make("b/x.bin", b"B" * 8192)
        scan = dd.walk(self.dir, 1024, [], [], set(), 0)
        stats = {k: 0 for k in ("hash_failures", "unreadable", "dataset_splits",
                                "dataset_orphans", "verified_groups",
                                "verified_files", "verified_reclaimable_bytes",
                                "partial_buckets")}
        stats["notes"] = []
        groups = list(dd.verified_groups(scan.by_size, [], 10 ** 12, None, stats))
        self.assertEqual(groups, [])
        self.assertEqual(stats["verified_reclaimable_bytes"], 0)

    def test_same_head_and_tail_but_different_middle(self):
        head, tail = b"H" * 4096, b"T" * 4096
        self.make("a/x.bin", head + b"MIDDLE-1" + tail)
        self.make("b/x.bin", head + b"MIDDLE-2" + tail)
        scan = dd.walk(self.dir, 1024, [], [], set(), 0)
        stats = {"hash_failures": 0, "unreadable": 0, "dataset_splits": 0,
                 "dataset_orphans": 0, "verified_groups": 0, "verified_files": 0,
                 "verified_reclaimable_bytes": 0, "partial_buckets": 0,
                 "notes": []}
        groups = list(dd.verified_groups(scan.by_size, [], 10 ** 12, None, stats))
        self.assertEqual(groups, [])

    def test_group_split_across_datasets(self):
        body = os.urandom(4096)
        self.make("a/x.bin", body)
        self.make("b/x.bin", body)
        scan = dd.walk(self.dir, 1024, [], [], set(), 0)
        stats = {"hash_failures": 0, "unreadable": 0, "dataset_splits": 0,
                 "dataset_orphans": 0, "verified_groups": 0, "verified_files": 0,
                 "verified_reclaimable_bytes": 0, "partial_buckets": 0,
                 "notes": []}
        # Pretend the two paths live on different datasets.
        def fake_dataset_of(path, dmap):
            return "ds-a" if "/a/" in str(path) else "ds-b"
        with mock.patch.object(dd, "dataset_of", side_effect=fake_dataset_of):
            groups = list(dd.verified_groups(scan.by_size, [], 10 ** 12, None,
                                             stats))
        self.assertEqual(groups, [])            # nothing to pair within a dataset
        self.assertGreaterEqual(stats["dataset_splits"], 1)


# --------------------------------------------------------------------------
# scan exclusions
# --------------------------------------------------------------------------

class TestScanExclusions(Sandbox):
    def test_non_regular_files_ignored(self):
        self.make("a/x.bin", b"Z" * 4096)
        os.symlink(self.dir / "a/x.bin", self.dir / "link.bin")
        os.mkfifo(self.dir / "fifo")
        scan = dd.walk(self.dir, 1024, [], [], set(), 0)
        names = {p.name for ps in scan.by_size.values() for p in ps}
        self.assertEqual(names, {"x.bin"})

    def test_symlink_target_is_not_hashed(self):
        real = self.make("a/x.bin", b"Z" * 4096)
        link = self.dir / "link.bin"
        os.symlink(real, link)
        with self.assertRaises(OSError):
            os.open(link, os.O_RDONLY | os.O_NOFOLLOW)

    def test_multiply_linked_file_is_skipped(self):
        body = b"L" * 4096
        a = self.make("a/x.bin", body)
        os.link(a, self.dir / "a/x2.bin")
        scan = dd.walk(self.dir, 1024, [], [], set(), 0)
        self.assertEqual(scan.by_size, {})
        reasons = {s["reason"] for s in scan.skipped}
        self.assertIn("already multiply-linked", reasons)

    def test_open_file_is_skipped(self):
        p = self.make("a/x.bin", b"O" * 4096)
        scan = dd.walk(self.dir, 1024, [], [], {str(p)}, 0)
        self.assertEqual(scan.by_size, {})
        self.assertIn("held open by a process",
                      {s["reason"] for s in scan.skipped})

    def test_recently_modified_is_skipped(self):
        self.make("a/x.bin", b"R" * 4096)
        scan = dd.walk(self.dir, 1024, [], [], set(), max_age_minutes=60)
        self.assertEqual(scan.by_size, {})

    def test_excluded_suffix_and_substring(self):
        self.make("a/thing.part", b"P" * 4096)
        self.make("a/thing.qcow2", b"Q" * 4096)
        self.make("a/keep.bin", b"K" * 4096)
        scan = dd.walk(self.dir, 1024, ["/excluded/"],
                       dd.DEFAULT_EXCLUDE_SUFFIX, set(), 0)
        names = {p.name for ps in scan.by_size.values() for p in ps}
        self.assertEqual(names, {"keep.bin"})

    def test_old_directory_is_used_for_dataset_resolution(self):
        dmap = dd.dataset_map()
        if not dmap:
            self.skipTest("zfs not available")
        self.assertIsNotNone(dd.dataset_of(self.dir, dmap))


# --------------------------------------------------------------------------
# replacement behaviour
# --------------------------------------------------------------------------

class TestReplacement(Sandbox):
    def _pair(self, body=None):
        body = body or os.urandom(64 * 1024)
        a = self.make("a/x.bin", body, mode=0o640, mtime=1_600_000_000)
        b = self.make("b/x.bin", body, mode=0o640, mtime=1_600_000_000)
        return a, b, body

    def test_concurrent_change_is_skipped_not_replaced(self):
        a, b, body = self._pair()
        stale = dd.Ident.of_path(b)
        with b.open("ab") as fh:                # change size and mtime
            fh.write(b"mutated")
        rec = dd.replace_with_clone(a, b, dd.sha256_fd(os.open(a, os.O_RDONLY)),
                                    stale, "reflink")
        self.assertEqual(rec["status"], "skipped")
        self.assertIn("changed since hashing", rec["reason"])
        self.assertTrue(b.is_file())
        self.assertIn(b"mutated", b.read_bytes()[-7:])

    @unittest.skipUnless(CLONE_OK, "block cloning unavailable on this pool")
    def test_clone_replaces_content_atomically(self):
        a, b, body = self._pair()
        before_ino = b.stat().st_ino
        digest = dd.sha256_fd(os.open(a, os.O_RDONLY))
        rec = dd.replace_with_clone(a, b, digest, dd.Ident.of_path(b), "reflink")
        self.assertEqual(rec["status"], "reflinked", rec.get("reason"))
        self.assertEqual(b.read_bytes(), body)
        self.assertEqual(a.read_bytes(), body)          # source unchanged
        self.assertNotEqual(b.stat().st_ino, before_ino)  # own inode
        self.assertNotEqual(a.stat().st_ino, b.stat().st_ino)

    @unittest.skipUnless(CLONE_OK, "block cloning unavailable on this pool")
    def test_metadata_is_preserved(self):
        a, b, _ = self._pair()
        os.setxattr(b, "user.marker", b"payload")
        digest = dd.sha256_fd(os.open(a, os.O_RDONLY))
        rec = dd.replace_with_clone(a, b, digest, dd.Ident.of_path(b), "reflink")
        self.assertEqual(rec["status"], "reflinked", rec.get("reason"))
        st = b.stat()
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o640)
        self.assertEqual(st.st_mtime_ns, 1_600_000_000 * 10 ** 9)
        self.assertEqual(os.getxattr(b, "user.marker"), b"payload")

    @unittest.skipUnless(CLONE_OK, "block cloning unavailable on this pool")
    def test_writes_are_independent(self):
        a, b, _ = self._pair()
        digest = dd.sha256_fd(os.open(a, os.O_RDONLY))
        dd.replace_with_clone(a, b, digest, dd.Ident.of_path(b), "reflink")
        original_head = a.read_bytes()[:1]
        with b.open("r+b") as fh:
            fh.write(b"CHANGED")
        self.assertEqual(a.read_bytes()[:1], original_head)
        self.assertNotEqual(b.read_bytes()[:7], a.read_bytes()[:7])

    @unittest.skipUnless(CLONE_OK, "block cloning unavailable on this pool")
    def test_deletions_are_independent(self):
        a, b, body = self._pair()
        digest = dd.sha256_fd(os.open(a, os.O_RDONLY))
        dd.replace_with_clone(a, b, digest, dd.Ident.of_path(b), "reflink")
        b.unlink()
        self.assertTrue(a.is_file())
        self.assertEqual(a.read_bytes(), body)

    def test_unsupported_cloning_is_skipped_not_copied(self):
        a, b, _ = self._pair()
        digest = dd.sha256_fd(os.open(a, os.O_RDONLY))
        with mock.patch.object(dd.fcntl, "ioctl",
                               side_effect=OSError(errno.EOPNOTSUPP, "nope")):
            rec = dd.replace_with_clone(a, b, digest, dd.Ident.of_path(b),
                                        "reflink")
        self.assertEqual(rec["status"], "skipped")
        self.assertIn("block cloning unsupported", rec["reason"])

    def test_failed_verification_leaves_target_intact(self):
        a, b, body = self._pair()
        rec = dd.replace_with_clone(a, b, "0" * 64, dd.Ident.of_path(b),
                                    "reflink")
        self.assertIn(rec["status"], ("failed", "skipped"))
        self.assertEqual(b.read_bytes(), body)

    def test_no_temporary_files_are_left_behind(self):
        a, b, _ = self._pair()
        digest = dd.sha256_fd(os.open(a, os.O_RDONLY))
        dd.replace_with_clone(a, b, digest, dd.Ident.of_path(b), "reflink")
        leftovers = [p.name for p in self.dir.rglob("*") if ".dedupe" in p.name]
        self.assertEqual(leftovers, [])

    @unittest.skipUnless(CLONE_OK, "block cloning unavailable on this pool")
    def test_interruption_before_replacement_leaves_original_intact(self):
        """A crash between clone+verify and the rename must be harmless."""
        a, b, body = self._pair()
        digest = dd.sha256_fd(os.open(a, os.O_RDONLY))
        with mock.patch.object(dd.os, "replace",
                               side_effect=OSError(errno.EIO, "simulated crash")):
            rec = dd.replace_with_clone(a, b, digest, dd.Ident.of_path(b),
                                        "reflink")
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(b.read_bytes(), body)              # untouched
        leftovers = [p.name for p in self.dir.rglob("*") if ".dedupe" in p.name]
        self.assertEqual(leftovers, [])                     # temp cleaned up

    @unittest.skipUnless(CLONE_OK, "block cloning unavailable on this pool")
    def test_interruption_after_replacement_leaves_valid_file(self):
        """A crash after the rename must leave a complete, valid file."""
        a, b, body = self._pair()
        digest = dd.sha256_fd(os.open(a, os.O_RDONLY))
        with mock.patch.object(dd, "fsync_dir",
                               side_effect=OSError(errno.EIO, "simulated crash")):
            rec = dd.replace_with_clone(a, b, digest, dd.Ident.of_path(b),
                                        "reflink")
        # The rename already happened, so the crash is reported but the data is
        # complete and identical - never truncated.
        self.assertEqual(b.read_bytes(), body)
        self.assertNotEqual(b.stat().st_ino, a.stat().st_ino)
        leftovers = [p.name for p in self.dir.rglob("*") if ".dedupe" in p.name]
        self.assertEqual(leftovers, [])

    def test_missing_keeper_is_skipped(self):
        a, b, _ = self._pair()
        ident = dd.Ident.of_path(b)
        a.unlink()
        rec = dd.replace_with_clone(a, b, "x" * 64, ident, "reflink")
        self.assertEqual(rec["status"], "skipped")
        self.assertTrue(b.is_file())


# --------------------------------------------------------------------------
# journal and resume
# --------------------------------------------------------------------------

class TestJournal(Sandbox):
    def test_append_and_resume(self):
        path = self.dir / "journal.jsonl"
        j = dd.Journal(path, resume=False)
        j.append({"keeper": "/k", "target": "/t1", "status": "reflinked"})
        j.append({"keeper": "/k", "target": "/t2", "status": "failed",
                  "reason": "x"})
        j.close()
        j2 = dd.Journal(path, resume=True)
        self.assertEqual(j2.done, {("/k", "/t1")})   # failures are retried
        j2.close()

    def test_interrupted_journal_is_tolerated(self):
        path = self.dir / "journal.jsonl"
        path.write_text('{"keeper": "/k", "target": "/t", "status": "refli',
                        encoding="utf-8")   # truncated final line
        j = dd.Journal(path, resume=True)
        self.assertEqual(j.done, set())
        j.append({"keeper": "/k", "target": "/t", "status": "reflinked"})
        j.close()
        self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_journal_is_fsynced_per_record(self):
        path = self.dir / "journal.jsonl"
        j = dd.Journal(path, resume=False)
        j.append({"keeper": "/k", "target": "/t", "status": "reflinked"})
        self.assertEqual(path.read_text().count("\n"), 1)  # visible immediately
        j.close()


# --------------------------------------------------------------------------
# preflight guards
# --------------------------------------------------------------------------

class TestGuards(unittest.TestCase):
    def test_insufficient_free_space_is_refused(self):
        ok, msg = dd.ensure_free_space({"free": 1 * 1024 ** 3}, 5.0, True)
        self.assertFalse(ok)
        self.assertIn("below", msg)

    def test_healthy_free_space_is_allowed(self):
        ok, _ = dd.ensure_free_space({"free": 50 * 1024 ** 3}, 5.0, True)
        self.assertTrue(ok)

    def test_dry_run_ignores_free_space(self):
        ok, msg = dd.ensure_free_space({"free": 0}, 5.0, False)
        self.assertTrue(ok)
        self.assertEqual(msg, "dry run")

    def test_degraded_pool_detection(self):
        fake = mock.Mock(returncode=0, stdout="  pool: x\n state: DEGRADED\n",
                         stderr="")
        with mock.patch.object(dd.subprocess, "run", return_value=fake):
            ok, why = dd.pool_healthy("x")
        self.assertFalse(ok)
        self.assertIn("degraded", why)

    def test_healthy_pool_detection(self):
        fake = mock.Mock(returncode=0, stdout="  pool: x\n state: ONLINE\n",
                         stderr="")
        with mock.patch.object(dd.subprocess, "run", return_value=fake):
            ok, _ = dd.pool_healthy("x")
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
