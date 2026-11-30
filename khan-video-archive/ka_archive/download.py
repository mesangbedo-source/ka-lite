"""yt-dlp driven acquisition of the canonical archive.

Quality policy: no resolution cap, no forced container.  yt-dlp is asked for
the highest-quality video stream plus the highest-quality audio stream and is
allowed to merge into whatever container that implies (mp4, mkv or webm).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import config, naming, state

YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")

UNAVAILABLE_MARKERS = (
    "video unavailable",
    "this video is unavailable",
    "private video",
    "has been removed",
    "account associated with this video has been terminated",
    "video has been removed by the uploader",
    "this video is not available",
    "members-only",
    "sign in to confirm your age",
    "incomplete youtube id",
    "requested format is not available",
)


def proxy_args() -> list[str]:
    """Explicit proxy for every yt-dlp invocation (see config.YTDLP_PROXY)."""
    return ["--proxy", config.YTDLP_PROXY] if config.YTDLP_PROXY else []


def cookie_args() -> list[str]:
    """Cookie jar plus the config bypass it needs (see config.YTDLP_COOKIES).

    Chrome's cookies are encrypted with a key held in the owner's login
    keyring, so `--cookies-from-browser chrome` only works inside an unlocked
    interactive session: elsewhere it aborts with "Environment variable
    DBUS_SESSION_BUS_ADDRESS is unset", or degrades to the BASICTEXT backend and
    silently decrypts zero cookies, which YouTube answers with "Please sign
    in".  A pre-exported jar removes that dependency, and --ignore-config keeps
    the unusable browser-extraction line out of the run.  The runtime is passed
    explicitly for the same reason.
    """
    if not config.YTDLP_COOKIES:
        return []
    args = ["--ignore-config", "--cookies", config.YTDLP_COOKIES]
    if config.YTDLP_JS_RUNTIME:
        args += ["--js-runtimes", config.YTDLP_JS_RUNTIME]
    return args


def proxy_reachable(timeout: float = 5.0) -> tuple[bool, str]:
    """Fail-fast check so a dead proxy cannot mark a whole queue FAILED."""
    import socket
    from urllib.parse import urlparse

    proxy = config.YTDLP_PROXY
    if not proxy:
        return True, "no proxy configured (direct)"
    parsed = urlparse(proxy if "://" in proxy else f"socks5://{proxy}")
    host, port = parsed.hostname, parsed.port or 1080
    if not host:
        return False, f"cannot parse proxy {proxy!r}"
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, f"{proxy} reachable"
    except OSError as exc:
        return False, f"proxy {host}:{port} unreachable: {exc}"


def staging_dir() -> Path:
    p = config.ARCHIVE_ROOT / ".staging"
    p.mkdir(parents=True, exist_ok=True)
    return p


def infojson_dir() -> Path:
    p = config.INFOJSON
    p.mkdir(parents=True, exist_ok=True)
    return p


# --------------------------------------------------------------------------
# ffprobe
# --------------------------------------------------------------------------

def probe_media(path: Path) -> dict | None:
    """Return stream/container facts, or None if the file is not playable."""
    if not path.is_file() or path.stat().st_size == 0:
        return None
    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return None
    if out.returncode != 0:
        return None
    try:
        data = json.loads(out.stdout or "{}")
    except ValueError:
        return None
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format") or {}
    duration = None
    for cand in (fmt.get("duration"), v.get("duration") if v else None):
        try:
            if cand and float(cand) > 0:
                duration = float(cand)
                break
        except (TypeError, ValueError):
            continue
    if v is None:
        return None
    return {
        # Raw ffprobe format family.  WebM and MKV both report
        # "matroska,webm" because WebM is a Matroska subset, so the file
        # extension is reported separately from the container family.
        "container": fmt.get("format_name") or "",
        "vcodec": v.get("codec_name"),
        "acodec": (a or {}).get("codec_name"),
        "pix_fmt": v.get("pix_fmt"),
        "width": v.get("width"),
        "height": v.get("height"),
        "duration": duration,
        "size_bytes": int(fmt.get("size") or path.stat().st_size),
        "has_audio": a is not None,
    }


def sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------
# existing-media discovery
# --------------------------------------------------------------------------

# NOTE: a YouTube id is wrapped in literal square brackets in our filenames,
# and `[`/`]` are glob metacharacters.  Every lookup therefore matches on
# plain string containment instead of using a glob pattern.


def media_for_id(directory: Path, youtube_id: str,
                 index: int | None = None) -> list[Path]:
    """Media files in `directory` belonging to `youtube_id`."""
    suffix = f"_[{youtube_id}]"
    prefix = f"{index:05d}_" if index is not None else ""
    out: list[Path] = []
    try:
        entries = list(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return out
    for p in entries:
        if not p.is_file():
            continue
        if suffix not in p.name or p.name.endswith(".info.json"):
            continue
        if prefix and not p.name.startswith(prefix):
            continue
        if p.suffix.lower() in config.MEDIA_EXTS:
            out.append(p)
    return out


def find_existing(youtube_id: str) -> list[Path]:
    """Any file in the managed archive tree that already carries this id."""
    if not config.MASTER_ARCHIVE.exists():
        return []
    suffix = f"_[{youtube_id}]"
    hits: list[Path] = []
    for p in config.MASTER_ARCHIVE.rglob("*"):
        if (p.is_file() and suffix in p.name
                and p.suffix.lower() in config.MEDIA_EXTS):
            hits.append(p)
    return hits


def legacy_candidates(youtube_id: str) -> list[Path]:
    """Loose files at the archive root or the KA Lite content dir."""
    out: list[Path] = []
    for p in (config.ARCHIVE_ROOT / f"{youtube_id}.mp4",
              config.KALITE_CONTENT / f"{youtube_id}.mp4"):
        try:
            if p.is_file():
                out.append(p)
        except PermissionError:
            pass
    try:
        for p in config.ARCHIVE_ROOT.iterdir():
            if (p.is_file() and youtube_id in p.name
                    and p.suffix.lower() in config.MEDIA_EXTS):
                out.append(p)
    except (PermissionError, FileNotFoundError):
        pass
    return out


# --------------------------------------------------------------------------
# metadata probe (no download)
# --------------------------------------------------------------------------

def probe_availability(conn, youtube_ids: list[str], pace: float | None = None) -> None:
    """Ask YouTube what is actually offered, without downloading."""
    pace = config.SLEEP_INTERVAL_MIN if pace is None else pace
    for n, ytid in enumerate(youtube_ids, 1):
        cmd = [
            "yt-dlp", "--no-warnings", "--skip-download", "--no-playlist",
            *proxy_args(), *cookie_args(),
            "-J", f"https://www.youtube.com/watch?v={ytid}",
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            _record_probe(conn, ytid, False, note="probe timeout")
            continue
        if r.returncode != 0:
            note = _classify_error(r.stderr or r.stdout)
            _record_probe(conn, ytid, False, note=note)
            print(f"[{n}/{len(youtube_ids)}] {ytid}  UNAVAILABLE ({note})")
            time.sleep(pace)
            continue
        try:
            data = json.loads(r.stdout)
        except ValueError:
            _record_probe(conn, ytid, False, note="unparseable metadata")
            continue
        videos = [f for f in data.get("formats", [])
                  if f.get("vcodec") not in (None, "none")]
        best = max(videos, key=lambda f: ((f.get("height") or 0),
                                          (f.get("tbr") or 0)), default=None)
        heights = sorted({f.get("height") for f in videos if f.get("height")})
        _record_probe(
            conn, ytid, True,
            best_height=(best or {}).get("height"),
            best_vcodec=(best or {}).get("vcodec"),
            best_acodec=(best or {}).get("acodec"),
            best_tbr=(best or {}).get("tbr"),
            all_heights=",".join(str(h) for h in heights),
            note=data.get("title", ""),
        )
        print(f"[{n}/{len(youtube_ids)}] {ytid}  ok  best={best.get('height') if best else '?'}p "
              f"{best.get('vcodec') if best else '?'}  heights={heights}")
        time.sleep(pace)


def _record_probe(conn, ytid, available, best_height=None, best_vcodec=None,
                  best_acodec=None, best_tbr=None, all_heights=None, note=""):
    conn.execute(
        "INSERT INTO availability_probe(youtube_id, probe_utc, available, "
        "best_height, best_vcodec, best_acodec, best_tbr, all_heights, note) "
        "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(youtube_id) DO UPDATE SET "
        "probe_utc=excluded.probe_utc, available=excluded.available, "
        "best_height=excluded.best_height, best_vcodec=excluded.best_vcodec, "
        "best_acodec=excluded.best_acodec, best_tbr=excluded.best_tbr, "
        "all_heights=excluded.all_heights, note=excluded.note",
        (ytid, state.now(), 1 if available else 0, best_height, best_vcodec,
         best_acodec, best_tbr, all_heights, note),
    )
    conn.commit()


# --------------------------------------------------------------------------
# download
# --------------------------------------------------------------------------

def _classify_error(text: str) -> str:
    low = (text or "").lower()
    for marker in UNAVAILABLE_MARKERS:
        if marker in low:
            return marker
    return "download error"


@dataclass
class Outcome:
    youtube_id: str
    status: str
    path: Path | None = None
    detail: str = ""


def output_template(directory: Path, index: int, title: str, youtube_id: str) -> str:
    base = naming.media_basename(index, title, youtube_id, config.TITLE_MAX_BYTES)
    # yt-dlp expands %(...)s, so a literal percent must be escaped.
    base = base.replace("%", "%%")
    return str(directory / f"{base}.%(ext)s")


def download_command(template: str, ytid: str) -> list[str]:
    """The exact yt-dlp invocation used to fetch one video.

    Kept separate from download_one() so the argument list -- proxy, cookie jar,
    pacing, output template -- can be asserted without touching the network.
    """
    return [
        "yt-dlp",
        "--no-playlist", "--no-warnings", "--no-progress",
        "--no-write-thumbnail", "--no-write-comments",
        "--write-info-json",
        "--no-mtime",
        "--continue",
        "--format", "bestvideo+bestaudio/best",
        "--retries", str(config.RETRIES),
        "--fragment-retries", str(config.RETRIES),
        "--retry-sleep", "linear=5:60",
        "--sleep-requests", str(config.SLEEP_REQUESTS),
        "--min-sleep-interval", str(config.SLEEP_INTERVAL_MIN),
        "--max-sleep-interval", str(config.SLEEP_INTERVAL_MAX),
        *proxy_args(),
        *cookie_args(),
        "--paths", f"temp:{staging_dir()}",
        "-o", template,
        f"https://www.youtube.com/watch?v={ytid}",
    ]


def download_one(conn, row, dry_run: bool = False) -> Outcome:
    ytid = row["youtube_id"]
    idx = row["global_index"]
    title = row["title"]

    meta_row = None
    try:
        from . import index as index_mod
        _, index_meta, _ = index_mod.load_frozen()
        meta_row = index_meta.get(idx)
    except SystemExit:
        pass
    if meta_row is None:
        return Outcome(ytid, "FAILED", detail="missing from frozen index")

    directory = config.MASTER_ARCHIVE / meta_row["curriculum_dir_rel"]
    directory.mkdir(parents=True, exist_ok=True)

    # 1. already inside the managed archive?
    existing = find_existing(ytid)
    if existing:
        best = existing[0]
        info = probe_media(best)
        if info:
            _mark_success(conn, ytid, best, info, status="PREVIOUSLY_EXISTING")
            _relocate_infojson(directory, idx, ytid)
            return Outcome(ytid, "PREVIOUSLY_EXISTING", best,
                           "reused managed copy")

    if dry_run:
        return Outcome(ytid, "PENDING", directory, "dry-run")

    # 2. download
    template = output_template(directory, idx, title, ytid)
    cmd = download_command(template, ytid)
    state.update_download(conn, ytid, status="DOWNLOADING", attempts=(row["attempts"] or 0) + 1)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    except subprocess.TimeoutExpired:
        state.update_download(conn, ytid, status="FAILED",
                             error_code="timeout", error_reason="yt-dlp timed out")
        return Outcome(ytid, "FAILED", detail="timeout")

    if r.returncode != 0:
        reason = _classify_error((r.stderr or "") + (r.stdout or ""))
        status = "UNAVAILABLE" if reason != "download error" else "FAILED"
        state.update_download(conn, ytid, status=status,
                              error_code=status.lower(), error_reason=reason)
        return Outcome(ytid, status, detail=reason)

    # 3. locate the produced file (extension is whatever yt-dlp chose)
    produced = sorted(
        media_for_id(directory, ytid, index=idx),
        key=lambda p: p.stat().st_size, reverse=True,
    )
    if not produced:
        state.update_download(conn, ytid, status="FAILED",
                              error_code="no_output",
                              error_reason="yt-dlp reported success but produced no media")
        return Outcome(ytid, "FAILED", detail="no output file")

    media = produced[0]
    info = probe_media(media)
    if not info:
        state.update_download(conn, ytid, status="FAILED",
                              error_code="invalid_media",
                              error_reason="ffprobe could not read the container")
        return Outcome(ytid, "FAILED", media, "ffprobe failed")

    _mark_success(conn, ytid, media, info, status="VERIFIED")
    _relocate_infojson(directory, idx, ytid)
    return Outcome(ytid, "VERIFIED", media)


def _mark_success(conn, ytid, path: Path, info: dict, status: str) -> None:
    digest = sha256_file(path)
    state.update_download(
        conn, ytid,
        status=status,
        out_path=str(path),
        container=info["container"],
        vcodec=info["vcodec"],
        acodec=info["acodec"],
        width=info["width"],
        height=info["height"],
        duration=info["duration"],
        size_bytes=info["size_bytes"],
        sha256=digest,
        verified=1,
        error_code=None,
        error_reason=None,
    )


def _relocate_infojson(directory: Path, idx: int, ytid: str) -> None:
    suffix = f"_[{ytid}].info.json"
    for p in list(directory.iterdir()):
        if not (p.is_file() and p.name.startswith(f"{idx:05d}_")
                and p.name.endswith(suffix)):
            continue
        dest = infojson_dir() / p.name
        try:
            shutil.move(str(p), str(dest))
        except OSError:
            p.unlink(missing_ok=True)
