"""Regression tests for the persistent candidate cache.

Run from `tools/`:

    python3 -m unittest discover -s tests -p "test_cache.py" -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ka_archive.dedupe_cache import (CandidateCache, bucket_fingerprint)  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.db = self.dir / "cache.sqlite"
        self.cache = CandidateCache(self.db)

    def tearDown(self):
        self.cache.close()
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def ident(self, name="f", content=b"x", times=None):
        p = self.dir / name
        p.write_bytes(content)
        st = p.stat()
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


class TestDigestCache(Base):
    def test_hit_after_store(self):
        i = self.ident()
        self.cache.put_digest(*i, "abc123")
        self.assertEqual(self.cache.digest_for(*i), "abc123")
        self.assertEqual(self.cache.stats.digest_hits, 1)
        self.assertEqual(self.cache.stats.bytes_avoided, i[2])

    def test_miss_when_mtime_changes(self):
        i = self.ident()
        self.cache.put_digest(*i, "abc123")
        changed = (i[0], i[1], i[2], i[3] + 1, i[4])
        self.assertIsNone(self.cache.digest_for(*changed))

    def test_miss_when_ctime_changes(self):
        i = self.ident()
        self.cache.put_digest(*i, "abc123")
        changed = (i[0], i[1], i[2], i[3], i[4] + 1)
        self.assertIsNone(self.cache.digest_for(*changed))

    def test_miss_when_content_and_size_change(self):
        i = self.ident(content=b"original")
        self.cache.put_digest(*i, "abc123")
        j = self.ident(content=b"longer content here")
        self.assertIsNone(self.cache.digest_for(*j))

    def test_inode_reuse_is_not_trusted(self):
        """Same inode+size but different times must miss."""
        i = self.ident()
        self.cache.put_digest(*i, "abc123")
        reused = (i[0], i[1], i[2], i[3] + 10, i[4] + 10)
        self.assertIsNone(self.cache.digest_for(*reused))

    def test_concurrent_modification_invalidates(self):
        p = self.dir / "f"
        p.write_bytes(b"a" * 4096)
        st = p.stat()
        i = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        self.cache.put_digest(*i, "d1")
        time.sleep(0.01)
        with p.open("ab") as fh:
            fh.write(b"more")
        st2 = p.stat()
        j = (st2.st_dev, st2.st_ino, st2.st_size, st2.st_mtime_ns, st2.st_ctime_ns)
        self.assertIsNone(self.cache.digest_for(*j))

    def test_overwrite_same_inode_updates_row(self):
        i = self.ident()
        self.cache.put_digest(*i, "old")
        j = (i[0], i[1], i[2], i[3] + 5, i[4] + 5)
        self.cache.put_digest(*j, "new")
        self.assertEqual(self.cache.digest_for(*j), "new")
        self.assertIsNone(self.cache.digest_for(*i))


class TestPairs(Base):
    def test_pair_round_trip(self):
        self.cache.record_pair("/k", "/t", "abc", 10, "replaced")
        self.assertEqual(self.cache.pair_status("/k", "/t"), "replaced")

    def test_pair_status_update(self):
        self.cache.record_pair("/k", "/t", "abc", 10, "failed")
        self.cache.record_pair("/k", "/t", "abc", 10, "replaced")
        self.assertEqual(self.cache.pair_status("/k", "/t"), "replaced")

    def test_seed_from_journal(self):
        j = self.dir / "journal.jsonl"
        j.write_text("\n".join([
            json.dumps({"status": "reflinked", "keeper": "/a", "target": "/b",
                        "sha256": "x", "size": 5}),
            json.dumps({"status": "failed", "keeper": "/c", "target": "/d"}),
            '{"status": "reflinked", "keeper": "/e"',       # truncated
        ]) + "\n", encoding="utf-8")
        n = self.cache.seed_from_journal(j)
        self.assertEqual(n, 1)
        self.assertEqual(self.cache.pair_status("/a", "/b"), "replaced")
        self.assertIsNone(self.cache.pair_status("/c", "/d"))

    def test_seed_is_idempotent(self):
        j = self.dir / "journal.jsonl"
        j.write_text(json.dumps({"status": "reflinked", "keeper": "/a",
                                 "target": "/b"}) + "\n")
        self.assertEqual(self.cache.seed_from_journal(j), 1)
        self.assertEqual(self.cache.seed_from_journal(j), 0)


class TestBuckets(Base):
    def test_fingerprint_is_order_independent(self):
        a = [(1, 2, 3, 4, 5), (6, 7, 8, 9, 10)]
        self.assertEqual(bucket_fingerprint(a), bucket_fingerprint(list(reversed(a))))

    def test_fingerprint_changes_with_membership(self):
        a = [(1, 2, 3, 4, 5)]
        b = [(1, 2, 3, 4, 5), (6, 7, 8, 9, 10)]
        self.assertNotEqual(bucket_fingerprint(a), bucket_fingerprint(b))

    def test_fingerprint_changes_when_a_file_changes(self):
        a = [(1, 2, 3, 4, 5)]
        b = [(1, 2, 3, 4, 6)]
        self.assertNotEqual(bucket_fingerprint(a), bucket_fingerprint(b))

    def test_bucket_done_requires_matching_fingerprint(self):
        fp = bucket_fingerprint([(1, 2, 3, 4, 5)])
        self.cache.mark_bucket(100, fp, 1, "done")
        self.assertTrue(self.cache.bucket_done(100, fp))
        self.assertFalse(self.cache.bucket_done(100, "different"))
        self.assertFalse(self.cache.bucket_done(200, fp))

    def test_bucket_state_must_be_done(self):
        fp = bucket_fingerprint([(1, 2, 3, 4, 5)])
        self.cache.mark_bucket(100, fp, 1, "seen")
        self.assertFalse(self.cache.bucket_done(100, fp))


class TestDurability(Base):
    def test_survives_reopen(self):
        i = self.ident()
        self.cache.put_digest(*i, "abc")
        self.cache.record_pair("/k", "/t", "abc", i[2], "replaced")
        self.cache.close()
        self.cache = CandidateCache(self.db)
        self.assertEqual(self.cache.digest_for(*i), "abc")
        self.assertEqual(self.cache.pair_status("/k", "/t"), "replaced")

    def test_schema_version_recorded(self):
        row = self.cache.conn.execute(
            "SELECT v FROM meta WHERE k='schema_version'").fetchone()
        self.assertEqual(row["v"], "1")

    def test_counts(self):
        i = self.ident()
        self.cache.put_digest(*i, "abc")
        self.cache.record_pair("/k", "/t", "abc", i[2], "replaced")
        self.cache.mark_bucket(i[2], "fp", 1, "done")
        c = self.cache.counts()
        self.assertEqual(c, {"file_hash": 1, "pair": 1, "bucket": 1})

    def test_readonly_cache_does_not_write(self):
        ro = CandidateCache(self.db, readonly=True)
        i = self.ident("other")
        ro.put_digest(*i, "should-not-persist")
        ro.close()
        self.assertIsNone(self.cache.digest_for(*i))


class TestCacheIsOnlyAHint(unittest.TestCase):
    """The cache must never authorise a replacement by itself."""

    def test_replacement_requires_fresh_identity_and_clone_verification(self):
        import importlib.util
        tools = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "dh", tools / "dedupe-hardlink.py")
        dh = importlib.util.module_from_spec(spec)
        sys.modules["dh"] = dh
        spec.loader.exec_module(dh)

        d = Path(tempfile.mkdtemp())
        try:
            a, b = d / "a.bin", d / "b.bin"
            body = b"z" * 65536
            a.write_bytes(body)
            b.write_bytes(body)
            stale = dh.Ident.of_path(b)
            # The file changes after the identity was captured.
            with b.open("ab") as fh:
                fh.write(b"tampered")
            rec = dh.replace_with_clone(a, b, "0" * 64, stale, "reflink")
            self.assertEqual(rec["status"], "skipped",
                             "a stale identity must abort the replacement")
            self.assertTrue(b.read_bytes().endswith(b"tampered"))
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
