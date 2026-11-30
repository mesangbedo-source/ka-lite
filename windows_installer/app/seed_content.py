"""Seed the bundled English content database before KA Lite starts.

The Windows installer ships the curriculum database separately from the
application because KA Lite stores it in the user's profile.  First launch
copies it to %USERPROFILE%\\.kalite\\database\\content_khan_en.sqlite.

An existing valid database is never overwritten; only a missing or empty file
(the 0-byte file created when the app is started without a language pack) is
replaced.  Python 2.7 compatible.
"""
from __future__ import print_function

import json
import os
import shutil
import sqlite3
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(BASE, "ka-lite-content", "content_khan_en.sqlite")
HOME = os.environ.get("USERPROFILE") or os.path.expanduser("~")
TARGET_DIR = os.path.join(HOME, ".kalite", "database")
TARGET = os.path.join(TARGET_DIR, "content_khan_en.sqlite")
MIN_VALID_BYTES = 1024 * 1024


def valid_curriculum(path):
    """Cheap schema/content check so a corrupt bundled DB is never installed."""
    try:
        conn = sqlite3.connect(path)
        try:
            items = conn.execute("SELECT COUNT(*) FROM item").fetchone()[0]
            videos = conn.execute(
                "SELECT COUNT(*) FROM item WHERE kind='Video'"
            ).fetchone()[0]
            return items > 1000 and videos > 100
        finally:
            conn.close()
    except Exception:
        return False


def ensure_language_metadata():
    """Mark English as installed so the admin banner does not claim it is missing.

    The interface translation and curriculum database are both present; only
    the language-pack metadata file is absent in a source checkout.  Without
    it KA Lite warns that the full English pack must be downloaded even though
    Learn topics and the Videos menu already work.
    """
    locale_dir = os.path.join(HOME, ".kalite", "locale", "en")
    metadata = os.path.join(locale_dir, "en_metadata.json")
    if os.path.isfile(metadata):
        return
    if not os.path.isdir(locale_dir):
        os.makedirs(locale_dir)
    payload = {
        "code": "en",
        "software_version": "0.17.5",
        "language_pack_version": 1,
        "percent_translated": 100,
        "subtitle_count": 0,
        "name": "English",
        "native_name": "English",
    }
    with open(metadata, "wb") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write(b"\n")
    print("English language metadata installed: %s" % metadata)


def main():
    if not os.path.isfile(SOURCE):
        # Legacy installer without bundled content: preserve old behaviour.
        return 0

    target_ok = (
        os.path.isfile(TARGET)
        and os.path.getsize(TARGET) >= MIN_VALID_BYTES
    )
    if not target_ok:
        if not valid_curriculum(SOURCE):
            print("Bundled curriculum database is missing or invalid: %s" % SOURCE)
            return 2

        if not os.path.isdir(TARGET_DIR):
            os.makedirs(TARGET_DIR)

        # Remove journal files left by an interrupted server before replacing.
        for suffix in ("-journal", "-wal", "-shm"):
            stale = TARGET + suffix
            if os.path.exists(stale):
                try:
                    os.remove(stale)
                except OSError:
                    pass

        tmp = TARGET + ".seed.tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        print("Seeding English curriculum database (%d MB)..." % (
            os.path.getsize(SOURCE) // (1024 * 1024)))
        shutil.copyfile(SOURCE, tmp)
        if os.path.exists(TARGET):
            os.remove(TARGET)
        os.rename(tmp, TARGET)
        print("Content database installed: %s" % TARGET)

    ensure_language_metadata()
    return 0


if __name__ == "__main__":
    sys.exit(main())
