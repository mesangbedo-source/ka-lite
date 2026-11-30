"""Offline tests for the archival toolkit.

Run from `tools/`:

    python3 -m unittest discover -s tests -v

No network access and no media downloads are required.  Tests that depend on
the recovered curriculum database are skipped when it is absent.
"""
from __future__ import annotations

import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ka_archive import config, db, export, index, naming  # noqa: E402

DB_PRESENT = config.CONTENT_DB.is_file()


class TestNaming(unittest.TestCase):
    def test_no_spaces_and_no_forbidden_characters(self):
        for title in [
            "Introduction to Grammar",
            'Writing: Syntax — Basic Example  | Writing & Language | SAT',
            "Irregular plural nouns – -f to -ves",
            "Choosing between its and it’s",
            "What is addition? What is subtraction?",
            "a/b\\c:d*e?f\"g<h>i|j",
        ]:
            out = naming.sanitize(title)
            self.assertNotIn(" ", out, title)
            for ch in '/\\:*?"<>|':
                self.assertNotIn(ch, out, title)
            self.assertTrue(out, title)

    def test_meaningful_punctuation_is_preserved(self):
        # Apostrophes and commas carry meaning in lesson titles.
        self.assertEqual(naming.sanitize("Choosing between its and it's"),
                         "Choosing_between_its_and_it's")
        self.assertEqual(naming.sanitize("Choosing between its and it’s"),
                         "Choosing_between_its_and_it’s")

    def test_byte_truncation_keeps_valid_utf8(self):
        title = "Ünïcödé" * 40
        out = naming.sanitize(title, max_bytes=80)
        self.assertLessEqual(len(out.encode("utf-8")), 80)
        out.encode("utf-8")  # must not raise

    def test_media_filename_convention(self):
        name = naming.media_filename(5339, "Introduction to Grammar",
                                     "O-6q-siuMik", ".webm")
        self.assertEqual(name, "05339_Introduction_to_Grammar_[O-6q-siuMik].webm")
        self.assertRegex(name, r"^\d{5}_[^\s]+_\[[A-Za-z0-9_-]{11}\]\.[A-Za-z0-9]+$")

    def test_index_is_five_digits_and_stable(self):
        # The identifier must not change when the title changes.
        a = naming.media_filename(1, "Old title", "y2-uaPiyoxc", ".webm")
        b = naming.media_filename(1, "A completely new title", "y2-uaPiyoxc", ".webm")
        self.assertTrue(a.startswith("00001_"))
        self.assertTrue(b.startswith("00001_"))

    def test_uniquify_is_deterministic_and_order_preserving(self):
        names = ["The_Noun", "The_Noun", "The_Noun", "The_Verb"]
        self.assertEqual(naming.uniquify(names),
                         ["The_Noun", "The_Noun_2", "The_Noun_3", "The_Verb"])
        self.assertEqual(naming.uniquify(names), naming.uniquify(names))

    def test_uniquify_is_case_insensitive(self):
        self.assertEqual(naming.uniquify(["abc", "ABC"]), ["abc", "ABC_2"])


class TestExportPolicy(unittest.TestCase):
    def test_already_compatible_is_copied(self):
        info = {"vcodec": "h264", "acodec": "aac", "pix_fmt": "yuv420p",
                "container": "mov"}
        self.assertEqual(export.plan_method(info), "copy")

    def test_compatible_streams_in_other_container_are_remuxed(self):
        info = {"vcodec": "h264", "acodec": "aac", "pix_fmt": "yuv420p",
                "container": "matroska"}
        self.assertEqual(export.plan_method(info), "remux")

    def test_audio_only_conversion(self):
        info = {"vcodec": "h264", "acodec": "opus", "pix_fmt": "yuv420p",
                "container": "matroska"}
        self.assertEqual(export.plan_method(info), "remux_audio")

    def test_modern_codecs_are_transcoded(self):
        for vcodec in ("av1", "vp9", "hevc"):
            info = {"vcodec": vcodec, "acodec": "opus", "pix_fmt": "yuv420p",
                    "container": "matroska"}
            self.assertEqual(export.plan_method(info), "transcode", vcodec)

    def test_high_bit_depth_forces_transcode(self):
        info = {"vcodec": "h264", "acodec": "aac", "pix_fmt": "yuv420p10le",
                "container": "mov"}
        self.assertEqual(export.plan_method(info), "transcode")

    def test_ffmpeg_always_requests_faststart_and_explicit_muxer(self):
        cmd = export.build_ffmpeg_cmd(Path("in.webm"), Path("out.mp4.part"),
                                      "transcode")
        self.assertIn("+faststart", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "mp4")
        self.assertIn("libx264", cmd)
        self.assertIn("aac", cmd)

    def test_existing_export_is_not_kept_when_worse(self):
        canonical = {"height": 1080, "width": 1920, "duration": 100,
                     "size_bytes": 100 * 2_000_000}
        legacy = {"height": 720, "width": 1280, "duration": 100,
                  "size_bytes": 100 * 200_000}
        self.assertFalse(export.existing_export_is_better(legacy, canonical))
        self.assertTrue(export.existing_export_is_better(canonical, canonical))


class TestYtdlpArgs(unittest.TestCase):
    """The yt-dlp flag builders must stay explicit and env-driven."""

    def _args(self, cookies: str, js_runtime: str = "node") -> list[str]:
        import importlib

        from ka_archive import download

        old = config.YTDLP_COOKIES, config.YTDLP_JS_RUNTIME
        config.YTDLP_COOKIES, config.YTDLP_JS_RUNTIME = cookies, js_runtime
        try:
            return download.cookie_args()
        finally:
            config.YTDLP_COOKIES, config.YTDLP_JS_RUNTIME = old

    def test_no_jar_keeps_previous_behaviour(self):
        """Without KA_YTDLP_COOKIES the user's config is left alone."""
        self.assertEqual(self._args(""), [])

    def test_jar_bypasses_user_config_and_names_a_runtime(self):
        args = self._args("/tmp/jar.txt")
        self.assertIn("--ignore-config", args)
        self.assertEqual(args[args.index("--cookies") + 1], "/tmp/jar.txt")
        self.assertEqual(args[args.index("--js-runtimes") + 1], "node")

    def test_runtime_may_be_disabled(self):
        self.assertNotIn("--js-runtimes", self._args("/tmp/jar.txt", ""))

    def test_download_command_carries_cookie_and_proxy_args(self):
        from ka_archive import download

        old = config.YTDLP_COOKIES, config.YTDLP_PROXY, config.ARCHIVE_ROOT
        config.YTDLP_COOKIES, config.YTDLP_PROXY = "/tmp/jar.txt", "socks5://h:1"
        try:
            with tempfile.TemporaryDirectory() as d:
                config.ARCHIVE_ROOT = Path(d)
                template = download.output_template(Path(d), 1, "T", "abc")
                cmd = download.download_command(template, "abc")
        finally:
            config.YTDLP_COOKIES, config.YTDLP_PROXY, config.ARCHIVE_ROOT = old
        self.assertEqual(cmd[cmd.index("--cookies") + 1], "/tmp/jar.txt")
        self.assertEqual(cmd[cmd.index("--proxy") + 1], "socks5://h:1")


@unittest.skipUnless(DB_PRESENT, f"curriculum database not found: {config.CONTENT_DB}")
class TestGlobalIndex(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = index.build()

    def test_counts_match_the_recovered_database(self):
        self.assertEqual(len(self.result.refs), 11235)
        self.assertEqual(len(self.result.videos), 8033)
        self.assertEqual(self.result.exercise_count, 2837)

    def test_index_is_dense_from_one(self):
        values = sorted(self.result.videos.values())
        self.assertEqual(values[0], 1)
        self.assertEqual(values[-1], 8033)
        self.assertEqual(values, list(range(1, 8034)))

    def test_index_is_deterministic(self):
        again = index.build()
        self.assertEqual(again.videos, self.result.videos)

    def test_each_video_keeps_one_index_across_references(self):
        by_id: dict[str, set[int]] = {}
        for ref in self.result.refs:
            by_id.setdefault(ref.youtube_id, set()).add(ref.global_index)
        multi = {k: v for k, v in by_id.items() if len(v) > 1}
        self.assertEqual(multi, {})

    def test_traversal_matches_the_recovered_tree_artefact(self):
        if not config.TREE_FILE.is_file():
            self.skipTest("tree artefact absent")
        artefact = index.parse_tree_file(config.TREE_FILE)
        self.assertEqual(artefact, index.tree_sequence(self.result))

    def test_all_youtube_ids_are_valid(self):
        pattern = re.compile(r"^[A-Za-z0-9_-]{11}$")
        bad = [y for y in self.result.videos if not pattern.match(y)]
        self.assertEqual(bad, [])

    def test_grammar_scope_uses_global_not_local_numbering(self):
        # English Grammar must inherit global indices from the whole
        # curriculum, never be renumbered from 00001.
        from ka_archive import select

        conn = db.connect()
        try:
            scope = select.discover(db.load_items(conn), self.result)
        finally:
            conn.close()
        indices = sorted({r["global_index"] for r in scope.refs})
        self.assertEqual(len(indices), 122)
        self.assertGreater(min(indices), 1)
        # Non-consecutive by design: other subjects own the numbers between.
        self.assertGreater(max(indices) - min(indices), len(indices))


@unittest.skipUnless(DB_PRESENT, "curriculum database not found")
class TestFrozenIndex(unittest.TestCase):
    def test_frozen_mapping_is_internally_consistent(self):
        if not index.mapping_path().is_file():
            self.skipTest("index not frozen yet")
        videos, meta, payload = index.load_frozen()
        self.assertEqual(len(videos), payload["count"])
        self.assertEqual(len(meta), payload["count"])
        for ytid, idx in videos.items():
            self.assertEqual(meta[idx]["youtube_id"], ytid)

    def test_frozen_index_matches_current_database(self):
        if not index.mapping_path().is_file():
            self.skipTest("index not frozen yet")
        import json
        payload = json.loads(index.mapping_path().read_text(encoding="utf-8"))
        self.assertEqual(payload["source_db_sha256"], db.fingerprint())


if __name__ == "__main__":
    unittest.main(verbosity=2)
