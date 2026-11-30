"""Central configuration for the Khan Academy archival pipeline.

Every path can be overridden with an environment variable so the same
code can be reused for other subjects, other channels, or a dry-run
sandbox without editing source.
"""
from __future__ import annotations

import os
from pathlib import Path

# --- roots -----------------------------------------------------------------

ARCHIVE_ROOT = Path(
    os.environ.get("KA_ARCHIVE_ROOT", "/srv/khan-video-archive")
).expanduser().resolve()

# Canonical, curriculum-organised media archive.  This directory is the
# torrent/preservation root; it must stay self-describing.
MASTER_ARCHIVE = ARCHIVE_ROOT / "Khan-Academy-Archive"

# Generated manifests, state database and yt-dlp provenance.
METADATA = MASTER_ARCHIVE / "metadata"
PLAYLISTS = MASTER_ARCHIVE / "playlists"
INFOJSON = METADATA / "yt-dlp-info"

# --- sources ---------------------------------------------------------------

# Authoritative KA Lite 0.17.x content database (read-only).
CONTENT_DB = Path(
    os.environ.get(
        "KA_CONTENT_DB",
        "/srv/ka-lite/content/database/content_khan_en.sqlite",
    )
).expanduser()

# Recovered curriculum tree (artefact used for cross-validation only).
TREE_FILE = ARCHIVE_ROOT / "ka_lite_video_curriculum_tree.txt"

# --- KA Lite ---------------------------------------------------------------

# Host path of the content directory bind-mounted read-only into the
# container at /content.  Verified with `docker inspect ka-lite`.
KALITE_CONTENT = Path(
    os.environ.get("KA_KALITE_CONTENT", "/srv/ka-lite/content")
).expanduser()

# How `ka_archive publish` places the validated H.264 MP4 beside the
# curriculum files:
#
#   hardlink  content/<id>.mp4 and the export store share one inode (default;
#             needs both paths on one filesystem, works with the Docker mount,
#             and keeps the upgrade/rollback path safe)
#   symlink   content/<id>.mp4 is a relative symlink into the export store
#             (the store should live under KALITE_CONTENT so the KA Lite
#             container can resolve it)
#   copy      a standalone copy is made and the staged file is removed
#
# Existing installations that relied on the copy behaviour keep it unless
# KA_PUBLISH_MODE is set.
PUBLISH_MODE = os.environ.get("KA_PUBLISH_MODE", "copy").strip().lower()
if PUBLISH_MODE == "link":
    PUBLISH_MODE = "hardlink"
if PUBLISH_MODE not in ("copy", "hardlink", "symlink"):
    raise SystemExit(
        "KA_PUBLISH_MODE must be copy, hardlink, symlink, or link "
        f"(got {PUBLISH_MODE!r})"
    )
PUBLISH_HELPER = os.environ.get("KA_PUBLISH_HELPER", "auto").strip().lower()
if PUBLISH_HELPER not in ("auto", "direct", "docker"):
    raise SystemExit(
        "KA_PUBLISH_HELPER must be auto, direct, or docker "
        f"(got {PUBLISH_HELPER!r})"
    )

# Where validated exports live.  In link modes this directory is permanent:
# content entries point at these files (symlink) or share their inodes
# (hardlink).  The default is inside the content root so a symlink target is
# visible inside the KA Lite container and a hardlink is always same-device.
_DEFAULT_STAGING = (
    KALITE_CONTENT / ".khan-video-archive" / "exports"
    if PUBLISH_MODE in ("hardlink", "symlink")
    else ARCHIVE_ROOT / "exports-staging"
)
EXPORT_STAGING = Path(
    os.environ.get("KA_EXPORT_STAGING", str(_DEFAULT_STAGING))
).expanduser()

KALITE_CONTAINER = os.environ.get("KA_KALITE_CONTAINER", "")

# Image used for narrowly scoped privileged file operations on the root-owned
# content directory.  It MUST NOT be the KA Lite service image: the service is
# supervised by `docker compose up --abort-on-container-exit`, and a throwaway
# container started from the same image is multiplexed into that stream, so its
# exit tears the whole KA Lite stack down (observed twice before this guard).
HELPER_IMAGE = os.environ.get("KA_HELPER_IMAGE", "alpine:latest")

# Where replaced exports are parked until the replacement is verified.  Must be
# on the same filesystem as KALITE_CONTENT so the final move is a rename.
BACKUP_DIR = Path(
    os.environ.get("KA_BACKUP_DIR", str(ARCHIVE_ROOT / "backups"))
).expanduser()

ROLLBACK_DIR = Path(
    os.environ.get("KA_ROLLBACK_DIR", str(BACKUP_DIR / "content-rollback"))
).expanduser()

# --- naming ----------------------------------------------------------------

# Visible portion of a sanitised title, UTF-8 bytes.  Full titles are
# always preserved in the manifests.
TITLE_MAX_BYTES = int(os.environ.get("KA_TITLE_MAX_BYTES", "80"))
FOLDER_MAX_BYTES = int(os.environ.get("KA_FOLDER_MAX_BYTES", "120"))

# Root topic of the recovered hierarchy; maps to MASTER_ARCHIVE itself.
ROOT_TOPIC_TITLE = "Khan Academy"

# --- state -----------------------------------------------------------------

STATE_DB = METADATA / "archive-state.sqlite"
INDEX_SCHEMA_VERSION = "1.0.0"
SELECTION_SCHEMA_VERSION = "1.0.0"

# --- media -----------------------------------------------------------------

# Containers we accept as canonical archive media.
MEDIA_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4a", ".flv", ".3gp")

# Quality policy (owner requirement: best available, never capped).
#
#   * the canonical archive keeps whatever yt-dlp merges from the
#     highest-bitrate video stream plus the highest-bitrate audio stream;
#     there is NO resolution cap (480/720/1080 are all wrong here).
#   * the KA Lite export is derived from that same best source so it can
#     never be worse than the archive.  If the canonical stream is already
#     H.264+AAC it is remuxed with `-c copy` (zero generations of loss);
#     otherwise it is transcoded once at high quality, preserving the
#     source resolution and never upscaling.
NO_RESOLUTION_CAP = True

# x264 settings for exports that genuinely need a video transcode.
EXPORT_CRF = int(os.environ.get("KA_EXPORT_CRF", "18"))
EXPORT_PRESET = os.environ.get("KA_EXPORT_PRESET", "slow")
EXPORT_AUDIO_BITRATE = os.environ.get("KA_EXPORT_AUDIO_BITRATE", "192k")
EXPORT_THREADS = int(
    os.environ.get("KA_EXPORT_THREADS", str(max(1, (os.cpu_count() or 4) // 2)))
)

# --- network ---------------------------------------------------------------
# Optional proxy for every yt-dlp invocation.  Passed explicitly rather than
# relying on ~/.config/yt-dlp/config, so the pipeline keeps working under a
# different HOME, an --ignore-config caller, or from systemd.
#
# Empty string disables the flag (hosts with direct access).
YTDLP_PROXY = os.environ.get("KA_YTDLP_PROXY", "")

# Cookie jar for authenticated requests.  When set, yt-dlp ignores the user's
# ~/.config/yt-dlp/config -- which may carry `--cookies-from-browser chrome` --
# and reads this pre-exported Netscape jar instead.  Browser extraction needs
# the owner's login keyring, reachable only over their session DBus, so a jar
# is what makes the worker survive systemd, `su`, cron and headless runs.
# Empty string keeps the previous behaviour (rely on the user config).
YTDLP_COOKIES = os.environ.get("KA_YTDLP_COOKIES", "")

# JavaScript runtime used to solve YouTube's "n" throttling challenge.  Only
# passed alongside a cookie jar, because --ignore-config also drops the
# `--js-runtimes node` line from the user config.
YTDLP_JS_RUNTIME = os.environ.get("KA_YTDLP_JS_RUNTIME", "node")

# YouTube requests are paced politely.
SLEEP_REQUESTS = float(os.environ.get("KA_SLEEP_REQUESTS", "1.0"))
SLEEP_INTERVAL_MIN = float(os.environ.get("KA_SLEEP_INTERVAL_MIN", "2"))
SLEEP_INTERVAL_MAX = float(os.environ.get("KA_SLEEP_INTERVAL_MAX", "6"))
RETRIES = int(os.environ.get("KA_RETRIES", "5"))

# Titles that are grammar-adjacent but classified by KA under a broader
# "Writing: Grammar" parent.  Included (parent is authoritative) but
# surfaced in the review report so the decision is never silent.
REVIEW_FLAGGED_PATTERNS = (
    "concision",
    "precision",
    "style and tone",
    "conventional expression",
    "frequently confused words",
)


def assert_helper_isolation() -> None:
    """Refuse to run a privileged helper container from the service image.

    KA Lite is supervised by `docker compose up --abort-on-container-exit`.  A
    throw-away container started from the same image is multiplexed into that
    compose log stream, so when it exits compose aborts and removes the whole
    KA Lite stack.  Observed twice in production before this guard existed.
    """
    if HELPER_IMAGE.startswith("ka-lite:"):
        raise SystemExit(
            f"refusing to use the KA Lite service image ({HELPER_IMAGE}) for "
            "helper containers: its exit aborts the supervised compose stack. "
            "Set KA_HELPER_IMAGE to a neutral image such as alpine:latest."
        )
