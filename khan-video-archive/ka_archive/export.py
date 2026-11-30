"""KA Lite MP4 export.

The canonical archive and the KA Lite content directory are different
products.  Nothing here ever moves, renames or overwrites canonical media.

Export decision table (best quality first, least work first):

  already H.264 + AAC + yuv420p in an mp4/mov container  -> copy
  H.264 + AAC in another container                        -> remux (-c copy)
  H.264 + non-AAC audio                                   -> remux, transcode audio only
  anything else (VP9/AV1/10-bit/...)                      -> transcode video,
                                                             AAC audio, source
                                                             resolution preserved

`-movflags +faststart` is always applied so the legacy player can start
before the whole file is fetched.  Output is written atomically: a
`.part` file is renamed only after ffprobe validation.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config, download, state


def target_name(youtube_id: str) -> str:
    return f"{youtube_id}.mp4"


def plan_method(info: dict) -> str:
    vcodec = (info.get("vcodec") or "").lower()
    acodec = (info.get("acodec") or "").lower()
    pix = (info.get("pix_fmt") or "").lower()
    container = (info.get("container") or "").lower()

    if vcodec != "h264":
        return "transcode"
    if pix and pix not in ("yuv420p", "yuvj420p"):
        return "transcode"
    if acodec in ("aac", "") and container in ("mp4", "mov"):
        return "copy"
    if acodec in ("aac", ""):
        return "remux"
    return "remux_audio"


def build_ffmpeg_cmd(src: Path, dst: Path, method: str) -> list[str]:
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(src),
           "-map", "0:v:0", "-map", "0:a:0?"]
    if method in ("copy", "remux"):
        cmd += ["-c", "copy"]
    elif method == "remux_audio":
        cmd += ["-c:v", "copy", "-c:a", "aac",
                "-b:a", config.EXPORT_AUDIO_BITRATE]
    else:  # transcode
        cmd += [
            "-c:v", "libx264",
            "-preset", config.EXPORT_PRESET,
            "-crf", str(config.EXPORT_CRF),
            "-profile:v", "high",
            "-pix_fmt", "yuv420p",
            "-threads", str(config.EXPORT_THREADS),
            # Audio: keep AAC if it already is, otherwise transcode.
            "-c:a", "aac",
            "-b:a", config.EXPORT_AUDIO_BITRATE,
        ]
    # The temporary name ends in `.part`, so the muxer must be explicit.
    cmd += ["-movflags", "+faststart", "-f", "mp4", str(dst)]
    return cmd


@dataclass
class ExportOutcome:
    youtube_id: str
    status: str
    path: Path | None = None
    detail: str = ""


def export_one(conn, row, dry_run: bool = False) -> ExportOutcome:
    ytid = row["youtube_id"]
    idx = row["global_index"]
    src = Path(row["out_path"]) if row["out_path"] else None

    if src is None or not src.is_file():
        state.update_export(conn, ytid, status="EXPORT_FAILED",
                            error_reason="canonical media missing")
        return ExportOutcome(ytid, "EXPORT_FAILED", detail="canonical media missing")

    src_info = download.probe_media(src)
    if src_info is None:
        state.update_export(conn, ytid, status="EXPORT_FAILED",
                            error_reason="canonical media unreadable")
        return ExportOutcome(ytid, "EXPORT_FAILED", detail="canonical unreadable")

    method = plan_method(src_info)
    config.EXPORT_STAGING.mkdir(parents=True, exist_ok=True)
    staged = config.EXPORT_STAGING / target_name(ytid)
    part = staged.with_suffix(".mp4.part")

    if dry_run:
        return ExportOutcome(ytid, "PENDING", staged, f"would {method}")

    # Idempotent: an already-validated staging file is reused.  In link
    # modes the staged file is also the published file, so a newer canonical
    # download must trigger a rebuild even though the staged path exists.
    reuse = staged.is_file() and download.probe_media(staged) is not None
    if reuse and config.PUBLISH_MODE in ("hardlink", "symlink"):
        try:
            reuse = staged.stat().st_mtime >= src.stat().st_mtime
        except OSError:
            reuse = False
    if not reuse:
        part.unlink(missing_ok=True)
        cmd = build_ffmpeg_cmd(src, part, method)
        print(f"  ffmpeg {method}: {src.name} -> {part.name}", flush=True)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
        except subprocess.TimeoutExpired:
            part.unlink(missing_ok=True)
            state.update_export(conn, ytid, status="EXPORT_FAILED",
                                error_reason="ffmpeg timeout")
            return ExportOutcome(ytid, "EXPORT_FAILED", detail="ffmpeg timeout")
        if r.returncode != 0 or not part.is_file():
            part.unlink(missing_ok=True)
            tail = (r.stderr or "")[-800:]
            state.update_export(conn, ytid, status="EXPORT_FAILED",
                                error_reason=f"ffmpeg failed: {tail}")
            return ExportOutcome(ytid, "EXPORT_FAILED", detail=tail[:200])
        out_info = download.probe_media(part)
        if not out_info or (out_info.get("vcodec") != "h264"):
            part.unlink(missing_ok=True)
            state.update_export(conn, ytid, status="EXPORT_FAILED",
                                error_reason="export did not validate as H.264")
            return ExportOutcome(ytid, "EXPORT_FAILED", detail="invalid export")
        os.replace(part, staged)

    out_info = download.probe_media(staged)
    if not out_info:
        state.update_export(conn, ytid, status="EXPORT_FAILED",
                            error_reason="staged export unreadable")
        return ExportOutcome(ytid, "EXPORT_FAILED", detail="staged unreadable")

    state.ensure_export_row(conn, ytid, idx)
    state.update_export(
        conn, ytid,
        status="EXPORTED",
        src_path=str(src),
        export_path=str(config.KALITE_CONTENT / target_name(ytid)),
        method=method,
        vcodec=out_info["vcodec"],
        acodec=out_info["acodec"],
        pix_fmt=out_info["pix_fmt"],
        width=out_info["width"],
        height=out_info["height"],
        duration=out_info["duration"],
        size_bytes=out_info["size_bytes"],
        sha256=download.sha256_file(staged),
        verified=1,
        error_reason=None,
    )
    return ExportOutcome(ytid, "EXPORTED", staged, method)


# --------------------------------------------------------------------------
# preserving pre-existing (lower quality) exports before replacement
# --------------------------------------------------------------------------

BACKUP_SCRIPT = r"""
set -e
mkdir -p /backup
copied=0
for name in $(cat /ids.txt); do
    src="/content/$name.mp4"
    dst="/backup/$name.mp4"
    [ -f "$src" ] || continue
    [ -f "$dst" ] && continue
    cp -p "$src" "$dst"
    copied=$((copied+1))
done
echo "backed_up=$copied"
"""


def legacy_export_ids(conn) -> list[str]:
    """In-scope ids that already have a file in the KA Lite content dir."""
    ids = []
    for row in conn.execute(
        "SELECT youtube_id FROM downloads ORDER BY global_index"
    ).fetchall():
        try:
            if (config.KALITE_CONTENT / target_name(row["youtube_id"])).is_file():
                ids.append(row["youtube_id"])
        except PermissionError:
            pass
    return ids


def backup_legacy_exports(conn, dry_run: bool = False) -> dict:
    """Copy any pre-existing export into a backup directory before replacing.

    Nothing is deleted: the 2016-era KA Lite encodes stay recoverable while
    the archive-derived high-quality export takes their place.
    """
    ids = legacy_export_ids(conn)
    if not ids:
        return {"backed_up": 0, "detail": "no legacy exports present"}
    if dry_run:
        return {"backed_up": 0, "detail": f"dry-run: {len(ids)} legacy files"}

    stage = config.ARCHIVE_ROOT / ".staging"
    stage.mkdir(parents=True, exist_ok=True)
    idfile = stage / "legacy-export-ids.txt"
    idfile.write_text("\n".join(ids) + "\n", encoding="utf-8")
    backup_dir = config.BACKUP_DIR / "content-ledger-pre-archive"
    backup_dir.mkdir(parents=True, exist_ok=True)
    config.assert_helper_isolation()
    cmd = [
        "docker", "run", "--rm", "--network", "none", "-u", "0:0",
        "-v", f"{config.KALITE_CONTENT}:/content:ro",
        "-v", f"{backup_dir}:/backup",
        "-v", f"{idfile}:/ids.txt:ro",
        "--entrypoint", "sh", config.HELPER_IMAGE, "-c", BACKUP_SCRIPT,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise SystemExit(f"legacy export backup failed: {r.stderr[-800:]}")
    n = 0
    for line in (r.stdout or "").splitlines():
        if line.startswith("backed_up="):
            n = int(line.split("=", 1)[1])
    return {"backed_up": n, "detail": (r.stdout or "").strip()}


def existing_export_is_better(existing: dict, canonical: dict) -> bool:
    """True only if the file already in the content dir is at least as good.

    The archive keeps the best available source, so an older export is only
    kept when it is not worse: same or higher resolution and a comparable
    bitrate.  Otherwise it is regenerated from the canonical media.
    """
    eh, ch = existing.get("height") or 0, canonical.get("height") or 0
    ew, cw = existing.get("width") or 0, canonical.get("width") or 0
    if (ew, eh) != (cw, ch):
        return (ew, eh) > (cw, ch)
    # Same geometry: compare approximate video bitrate.
    ed, cd = existing.get("duration") or 0, canonical.get("duration") or 0
    if not ed or not cd:
        return False
    e_rate = (existing.get("size_bytes") or 0) / ed
    c_rate = (canonical.get("size_bytes") or 0) / cd
    return e_rate >= 0.75 * c_rate


# --------------------------------------------------------------------------
# publishing into the KA Lite content directory
# --------------------------------------------------------------------------

def content_target(youtube_id: str) -> Path:
    return config.KALITE_CONTENT / target_name(youtube_id)


def staged_export(youtube_id: str) -> Path:
    return config.EXPORT_STAGING / target_name(youtube_id)


def _link_target(staged: Path) -> str:
    """Relative link target so a symlink survives inside the content mount."""
    try:
        return os.path.relpath(staged, config.KALITE_CONTENT)
    except ValueError:
        return str(staged)


def _atomic_publish(staged: Path, target: Path, mode: str) -> str:
    """Create the content entry beside the target, then rename it into place."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.ka-{os.getpid()}.tmp"
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass

    if mode == "hardlink":
        try:
            os.link(staged, tmp)
        except OSError as exc:
            raise SystemExit(
                f"hardlink publish failed for {target.name}: {exc}. "
                "KA_EXPORT_STAGING and KA_KALITE_CONTENT must be on the same "
                "filesystem; otherwise set KA_PUBLISH_MODE=symlink or copy."
            ) from exc
    elif mode == "symlink":
        os.symlink(_link_target(staged), tmp)
    elif mode == "copy":
        shutil.copy2(staged, tmp)
        os.chmod(tmp, 0o444)
    else:
        raise SystemExit(f"unknown publish mode: {mode}")

    os.replace(tmp, target)
    return mode


def publish_one(staged: Path, target: Path, mode: str | None = None,
                replace: bool = True) -> str:
    """Publish one staged MP4 and return linked|copied|exists.

    Raises PermissionError when the process cannot write the content
    directory; callers may retry through the Docker helper.
    """
    mode = mode or config.PUBLISH_MODE
    if not staged.is_file():
        return "missing"
    if target.exists() or target.is_symlink():
        try:
            if target.samefile(staged):
                return "exists"
        except OSError:
            pass
        if not replace:
            return "exists"
    return _atomic_publish(staged, target, mode)


def _docker_publish(staged: Path, target: Path, mode: str) -> str:
    """Run the narrowly scoped link/copy step as root in a throw-away container."""
    config.assert_helper_isolation()
    name = target.name
    link_target = _link_target(staged)

    # A hardlink cannot cross a mount point even when both mounts refer to the
    # same filesystem, so when the store is inside content we mount content once
    # and address the source through /content.
    content = config.KALITE_CONTENT.resolve()
    store = config.EXPORT_STAGING.resolve()
    store_inside = store == content or content in store.parents
    if store_inside:
        rel = store.relative_to(content)
        src = f"/content/{rel}/{name}"
        mounts = ["-v", f"{content}:/content"]
    else:
        src = f"/staging/{name}"
        mounts = [
            "-v", f"{store}:/staging",
            "-v", f"{content}:/content",
        ]

    if mode == "hardlink":
        action = f'ln "{src}" "$tmp"'
    elif mode == "symlink":
        action = f'ln -s {shlex.quote(link_target)} "$tmp"'
    elif mode == "copy":
        action = f'cp -f "{src}" "$tmp" && chmod 0444 "$tmp"'
    else:
        raise SystemExit(f"unknown publish mode: {mode}")

    script = f"""
set -e
dst="/content/{name}"
tmp="/content/.{name}.ka-$$.tmp"
rm -f "$tmp"
{action}
mv -f "$tmp" "$dst"
echo published=1
"""
    cmd = [
        "docker", "run", "--rm", "--network", "none", "-u", "0:0",
        *mounts,
        "--entrypoint", "sh", config.HELPER_IMAGE, "-c", script,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise SystemExit(f"publish failed: {(r.stderr or '')[-800:]}")
    return "linked" if mode in ("hardlink", "symlink") else "copied"


def publish(conn, dry_run: bool = False) -> dict:
    """Publish every validated MP4 in the export store into content.

    Direct writes are attempted first.  If the content root is root-owned
    (the normal Docker layout), the same operation is retried in the helper
    container, so the worker itself stays unprivileged.
    """
    staged = sorted(config.EXPORT_STAGING.glob("*.mp4"))
    if not staged:
        return {"published": 0, "detail": "nothing staged"}
    if dry_run:
        return {
            "published": 0,
            "detail": f"dry-run: {len(staged)} staged ({config.PUBLISH_MODE})",
        }

    mode = config.PUBLISH_MODE
    published = 0
    skipped = 0
    for src in staged:
        target = config.KALITE_CONTENT / src.name
        try:
            outcome = publish_one(src, target, mode=mode, replace=True)
        except PermissionError:
            if config.PUBLISH_HELPER in ("auto", "docker"):
                outcome = _docker_publish(src, target, mode)
            else:
                raise SystemExit(
                    f"cannot write {config.KALITE_CONTENT} and "
                    "KA_PUBLISH_HELPER=direct. Run publish with sudo or set "
                    "KA_PUBLISH_HELPER=docker."
                )
        if outcome == "exists":
            skipped += 1
            continue
        published += 1
        if mode == "copy":
            # The copy is self-contained; the staging file is no longer needed.
            src.unlink(missing_ok=True)

    return {
        "published": published,
        "skipped": skipped,
        "mode": mode,
        "detail": f"published {published}, skipped {skipped} ({mode})",
    }


def verify_published(conn) -> list[dict]:
    """Re-probe every exported file from the host side."""
    results = []
    for row in conn.execute(
        "SELECT youtube_id, global_index FROM exports WHERE status IN "
        "('EXPORTED','REUSED') ORDER BY global_index"
    ).fetchall():
        p = config.KALITE_CONTENT / target_name(row["youtube_id"])
        info = download.probe_media(p)
        results.append({
            "youtube_id": row["youtube_id"],
            "global_index": row["global_index"],
            "path": str(p),
            "ok": info is not None and info.get("vcodec") == "h264",
            "info": info,
        })
    return results


def service_container_present(name: str | None = None) -> bool:
    """Verify the KA Lite service container still exists."""
    name = name or config.KALITE_CONTAINER
    if not name:
        return False
    r = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Status}}", name],
        capture_output=True, text=True)
    return r.returncode == 0 and "running" in (r.stdout or "")


def scan_kalite(dry_run: bool = False) -> str:
    """Run KA Lite's own annotation scan (the documented 0.17.x mechanism)."""
    if not config.KALITE_CONTAINER:
        raise SystemExit(
            "KA_KALITE_CONTAINER is empty; set it to the KA Lite container "
            "name to run videoscan, or run the scan manually."
        )
    cmd = ["docker", "exec", "-u", "10001", config.KALITE_CONTAINER,
           "kalite", "manage", "videoscan", "--foreground"]
    if dry_run:
        return "dry-run: " + " ".join(cmd)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    return (r.stdout or "") + (r.stderr or "")
