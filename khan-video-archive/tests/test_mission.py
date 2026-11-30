"""Tests for the multi-subject archive mission.

Covers priority classification, storage-reserve arithmetic, the evidence-based
replacement decision, queue ordering and the single-instance worker lock.

Run with:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ka_archive import capacity, config, priority, queue, runner, upgrade  # noqa: E402

GIB = 1024 ** 3


class TestPriorityMapping(unittest.TestCase):
    def test_top_level_branches(self):
        cases = {
            "Math / Algebra I / Linear equations": priority.MATH,
            "Science / Biology / Cells": priority.SCIENCE,
            "Computing / Computer science / Algorithms": priority.SCIENCE,
            "College admissions / Financial aid": priority.COLLEGE,
            "Test prep / SAT / Math": priority.TESTPREP,
            "Arts and humanities / Grammar": priority.REMAINING,
            "Economics and finance / Finance": priority.REMAINING,
            "Partner content / NASA": priority.REMAINING,
            "KA Educator / Classroom": priority.REMAINING,
        }
        for path, expected in cases.items():
            self.assertEqual(priority.classify_path(path), expected, path)

    def test_africa_detection_is_specific(self):
        africa = [
            "Arts and humanities / Art of Africa / Benin",
            "Arts and humanities / World history / Africa: 1100-1980 C.E. / Mali",
            "Arts and humanities / World history / West Africa",
            "Arts and humanities / World history / Central Africa",
        ]
        not_africa = [
            # Broad survey naming several regions is not Africa-focused.
            "Arts and humanities / World history / Asia, Africa, Europe, "
            "Latin America and the Middle East",
            "Arts and humanities / World history / World War I",
        ]
        for p in africa:
            self.assertEqual(priority.classify_path(p), priority.AFRICA, p)
        for p in not_africa:
            self.assertNotEqual(priority.classify_path(p), priority.AFRICA, p)

    def test_africa_beats_lower_priority_branch(self):
        # A lesson inside an Africa topic under Test prep still counts as Africa.
        self.assertEqual(
            priority.classify_path("Test prep / MCAT / Art of Africa"),
            priority.AFRICA)

    def test_is_africa_segment_rejects_region_lists(self):
        self.assertTrue(priority.is_africa_segment("Southern Africa"))
        self.assertFalse(priority.is_africa_segment(
            "Asia, Africa, Europe, Latin America and the Middle East"))
        self.assertFalse(priority.is_africa_segment("African-American literature "
                                                    "and Europe"))

    def test_priority_rank_order_matches_mission(self):
        self.assertEqual(priority.PRIORITY_ORDER,
                         [priority.MATH, priority.SCIENCE, priority.AFRICA,
                          priority.COLLEGE, priority.TESTPREP,
                          priority.REMAINING])
        self.assertEqual(priority.PRIORITY_RANK[priority.MATH], 1)
        self.assertEqual(priority.PRIORITY_RANK[priority.REMAINING], 6)


class TestCapacity(unittest.TestCase):
    def test_reserve_is_greater_of_five_percent_and_100_gib(self):
        # 5% of 5.4 TiB dominates the 100 GiB floor.
        reserve, source = capacity._reserve_for(
            int(5472 * GIB), 0.05, 100, None, "archive")
        self.assertAlmostEqual(reserve / GIB, 273.6, places=1)
        self.assertIn("5%", source)

        # On a small filesystem the 100 GiB floor dominates.
        reserve, source = capacity._reserve_for(int(500 * GIB), 0.05, 100,
                                                None, "archive")
        self.assertEqual(reserve, 100 * GIB)
        self.assertIn("floor", source)

    def test_owner_override_wins(self):
        reserve, source = capacity._reserve_for(int(5472 * GIB), 0.05, 100,
                                                10, "archive")
        self.assertEqual(reserve, 10 * GIB)
        self.assertIn("override", source)

    def test_estimate_covers_merge_headroom(self):
        self.assertEqual(capacity.estimate_need(100 * 1024 * 1024),
                         200 * 1024 * 1024)
        # Unknown size falls back to the conservative default.
        self.assertGreaterEqual(capacity.estimate_need(0), 50 * 1024 * 1024)

    def _stats(self, free_gib, reserve_gib, total_gib=5472):
        return capacity.FsStats(
            path="/x", total=int(total_gib * GIB),
            used=int((total_gib - free_gib) * GIB), free=int(free_gib * GIB),
            inode_total=0, inode_free=0,
            reserve=int(reserve_gib * GIB), reserve_source="test")

    def test_below_reserve_blocks_downloads(self):
        a = self._stats(free_gib=21.7, reserve_gib=273.6)
        k = self._stats(free_gib=340, reserve_gib=132, total_gib=2642)
        ok, why = capacity.can_start_next(100 * 1024 * 1024, a, k)
        self.assertFalse(ok)
        self.assertIn("below reserve", why)

    def test_healthy_filesystems_allow_downloads(self):
        a = self._stats(free_gib=900, reserve_gib=273.6)
        k = self._stats(free_gib=340, reserve_gib=132, total_gib=2642)
        ok, why = capacity.can_start_next(100 * 1024 * 1024, a, k)
        self.assertTrue(ok, why)

    def test_headroom_smaller_than_next_video_blocks(self):
        a = self._stats(free_gib=274, reserve_gib=273.6)   # 0.4 GiB headroom
        k = self._stats(free_gib=340, reserve_gib=132, total_gib=2642)
        ok, why = capacity.can_start_next(1500 * 1024 * 1024, a, k)
        self.assertFalse(ok)
        self.assertIn("headroom", why)

    def test_kalite_filesystem_is_checked_independently(self):
        a = self._stats(free_gib=900, reserve_gib=273.6)
        k = self._stats(free_gib=10, reserve_gib=132, total_gib=2642)
        ok, why = capacity.can_start_next(100 * 1024 * 1024, a, k)
        self.assertFalse(ok)
        self.assertIn("KA Lite export filesystem", why)

    def test_btrfs_zero_inode_report_is_not_a_failure(self):
        s = capacity.FsStats(path="/x", total=10 * GIB, used=GIB,
                             free=9 * GIB, inode_total=0, inode_free=0,
                             reserve=GIB, reserve_source="test")
        self.assertTrue(s.inodes_ok)
        self.assertTrue(s.ok)


class TestUpgradeDecision(unittest.TestCase):
    def _info(self, h, w=None, kbps=200.0, dur=100.0, vcodec="h264",
              acodec="aac", pix="yuv420p", container="mov"):
        w = w or int(h * 16 / 9)
        size = int(kbps * 1000 / 8 * dur)
        return {"height": h, "width": w, "duration": dur,
                "size_bytes": size, "vcodec": vcodec, "acodec": acodec,
                "pix_fmt": pix, "container": container}

    def test_never_downgrades_resolution(self):
        v = upgrade.evaluate(self._info(480), self._info(1080))
        self.assertEqual(v.decision, "retain")
        self.assertIn("never downgrade", v.reason)

    def test_upgrades_when_resolution_and_bitrate_improve(self):
        v = upgrade.evaluate(self._info(1080, kbps=250), self._info(480, kbps=160))
        self.assertEqual(v.decision, "upgrade")

    def test_retains_starved_high_resolution_rendition(self):
        v = upgrade.evaluate(self._info(1080, kbps=40), self._info(720, kbps=400))
        self.assertEqual(v.decision, "retain")
        self.assertIn("materially lower bitrate", v.reason)

    def test_same_resolution_needs_material_bitrate_gain(self):
        self.assertEqual(
            upgrade.evaluate(self._info(720, kbps=310), self._info(720, kbps=200)).decision,
            "upgrade")
        self.assertEqual(
            upgrade.evaluate(self._info(720, kbps=210), self._info(720, kbps=200)).decision,
            "retain")

    def test_incompatible_incumbent_is_replaced_on_compatibility(self):
        old = self._info(1080, kbps=900, vcodec="vp9", acodec="opus",
                         pix="yuv420p", container="matroska")
        v = upgrade.evaluate(self._info(480, kbps=100), old)
        self.assertEqual(v.decision, "upgrade")
        self.assertIn("not KA Lite compatible", v.reason)

    def test_missing_incumbent_means_first_export(self):
        self.assertEqual(upgrade.evaluate(self._info(720), None).decision, "export")

    def test_compatibility_predicate(self):
        self.assertTrue(upgrade.is_compatible(self._info(720)))
        self.assertFalse(upgrade.is_compatible(
            self._info(720, vcodec="hevc")))
        self.assertFalse(upgrade.is_compatible(
            self._info(720, acodec="opus", container="matroska")))
        self.assertFalse(upgrade.is_compatible(
            self._info(720, pix="yuv444p")))


class TestWorkerLock(unittest.TestCase):
    def test_second_instance_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            lock = Path(d) / "worker.lock"
            with runner.WorkerLock(lock):
                with self.assertRaises(runner.AlreadyRunning):
                    with runner.WorkerLock(lock):
                        pass
            # Released: acquiring again must succeed.
            with runner.WorkerLock(lock):
                pass


@unittest.skipUnless(config.STATE_DB.exists() and config.CONTENT_DB.is_file(),
                     "state database not initialised")
class TestQueueOrdering(unittest.TestCase):
    def test_runnable_is_ordered_by_priority_then_global_index(self):
        from ka_archive import index, state

        conn = state.connect()
        try:
            rows = queue.runnable(conn, limit=500)
        finally:
            conn.close()
        if not rows:
            self.skipTest("queue empty")
        keys = [(r["priority"], r["global_index"]) for r in rows]
        self.assertEqual(keys, sorted(keys))

    def test_completed_and_unavailable_are_not_runnable(self):
        from ka_archive import state

        conn = state.connect()
        try:
            rows = queue.runnable(conn)
        finally:
            conn.close()
        for r in rows:
            self.assertNotIn(r["status"], queue.DONE_STATUSES)
            self.assertNotIn(r["status"], queue.TERMINAL_STATUSES)

    def test_queue_covers_every_indexed_video(self):
        from ka_archive import index, state

        frozen, _, _ = index.load_frozen()
        conn = state.connect()
        try:
            n = conn.execute("SELECT COUNT(*) c FROM queue").fetchone()["c"]
            ids = {r["youtube_id"] for r in
                   conn.execute("SELECT youtube_id FROM queue").fetchall()}
        finally:
            conn.close()
        self.assertEqual(n, len(frozen))
        self.assertEqual(ids, set(frozen))

    def test_deferred_holds_only_terminal_states(self):
        from ka_archive import state

        conn = state.connect()
        try:
            rows = queue.deferred(conn)
        finally:
            conn.close()
        for r in rows:
            self.assertIn(r["status"], queue.TERMINAL_STATUSES)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestProxyConfiguration(unittest.TestCase):
    """A configured proxy is passed explicitly to every yt-dlp call."""

    def test_proxy_is_configured_and_passed_explicitly(self):
        from ka_archive import config, download

        original = config.YTDLP_PROXY
        try:
            config.YTDLP_PROXY = "socks5://h:1"
            args = download.proxy_args()
            self.assertEqual(args, ["--proxy", config.YTDLP_PROXY])
        finally:
            config.YTDLP_PROXY = original

    def test_proxy_can_be_disabled_explicitly(self):
        import os

        from ka_archive import config, download

        original = config.YTDLP_PROXY
        try:
            config.YTDLP_PROXY = ""
            self.assertEqual(download.proxy_args(), [])
            self.assertEqual(download.proxy_reachable(), (True, "no proxy configured (direct)"))
        finally:
            config.YTDLP_PROXY = original

    def test_unparseable_proxy_is_reported_not_crashed(self):
        from ka_archive import config, download

        original = config.YTDLP_PROXY
        try:
            config.YTDLP_PROXY = "socks5://"
            ok, detail = download.proxy_reachable(timeout=0.2)
            self.assertFalse(ok)
            self.assertIn("cannot parse", detail)
        finally:
            config.YTDLP_PROXY = original
