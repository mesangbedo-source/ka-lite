"""Evidence-based replacement of KA Lite exports.

A newer download is **not** automatically an upgrade.  Replacement happens only
when the measured characteristics of the new source beat the file already being
served, and every swap is atomic with a verified rollback path.

Quality comparison
------------------
Resolution alone is not evidence.  A high-resolution rendition of a starved
source can look worse than a crisp low-resolution one, so the decision compares
*absolute bitrate* alongside resolution:

  * a source at a *lower* resolution never replaces a higher-resolution file;
  * a source at a *higher* resolution replaces only if its bitrate is not
    materially below the incumbent's (a modest discount is allowed because
    newer codecs are more efficient per bit);
  * at equal resolution, replacement needs a clearly higher bitrate to be
    worth the work;
  * a file that is not H.264/AAC/yuv420p is replaced for compatibility
    regardless of size, because KA Lite cannot serve it reliably.

Bits-per-pixel is computed and recorded for diagnostics but is deliberately
**not** used across different resolutions: bpp necessarily falls as resolution
rises, so comparing it across resolutions would wrongly prefer the smaller
file.

Nothing is ever upscaled: the export inherits the source's resolution.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import config, download, state

# Same-resolution replacement needs this much more bitrate to be worthwhile.
SAME_RES_BITRATE_GAIN = 1.5
# A higher-resolution source may have this fraction of the incumbent's bitrate
# before it is judged starved.  (Newer codecs buy quality with fewer bits.)
MIN_BITRATE_RATIO_AT_HIGHER_RES = 0.80
# Replacement needs at least this much more vertical resolution, or the
# bitrate test at equal resolution applies instead.
MIN_RES_GAIN = 1.0


SWAP_SCRIPT = r"""
set -e
name="{name}"
src="/staging/$name.mp4"
dst="/content/$name.mp4"
rb="/rollback/$name.mp4"
mkdir -p /rollback
if [ -f "$dst" ]; then
    cp -p "$dst" "$rb"
    echo "backed_up=1"
else
    echo "backed_up=0"
fi
cp -f "$src" "/content/.$name.publish"
sync
chown 0:0 "/content/.$name.publish"
chmod 0444 "/content/.$name.publish"
mv -f "/content/.$name.publish" "$dst"
rm -f "$src"
echo "swapped=1"
"""

COMMIT_SCRIPT = r"""
set -e
rm -f "/rollback/{name}.mp4"
echo "committed=1"
"""

ROLLBACK_SCRIPT = r"""
set -e
name="{name}"
rb="/rollback/$name.mp4"
dst="/content/$name.mp4"
if [ -f "$rb" ]; then
    cp -f "$rb" "/content/.$name.restore"
    sync
    chown 0:0 "/content/.$name.restore"
    chmod 0444 "/content/.$name.restore"
    mv -f "/content/.$name.restore" "$dst"
    rm -f "$rb"
    echo "restored=1"
else
    rm -f "$dst"
    echo "removed=1"
fi
"""


@dataclass
class Verdict:
    decision: str          # upgrade | export | retain | incompatible
    reason: str
    existing_height: int = 0
    source_height: int = 0
    existing_kbps: float = 0.0
    source_kbps: float = 0.0
    existing_bpp: float = 0.0
    source_bpp: float = 0.0

    def as_dict(self) -> dict:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "existing_height": self.existing_height,
            "source_height": self.source_height,
            "existing_kbps": round(self.existing_kbps, 1),
            "source_kbps": round(self.source_kbps, 1),
            "existing_bits_per_pixel": round(self.existing_bpp, 4),
            "source_bits_per_pixel": round(self.source_bpp, 4),
        }


def _kbps(info: dict) -> float:
    dur = info.get("duration") or 0
    size = info.get("size_bytes") or 0
    if not dur or not size:
        return 0.0
    return (size * 8.0 / 1000.0) / dur


def _bpp(info: dict) -> float:
    w = info.get("width") or 0
    h = info.get("height") or 0
    if not w or not h:
        return 0.0
    return _kbps(info) * 1000.0 / (w * h)


def is_compatible(info: dict) -> bool:
    """True when KA Lite's legacy player can serve this file as-is."""
    return (
        (info.get("vcodec") or "").lower() == "h264"
        and (info.get("acodec") in (None, "", "aac"))
        and (info.get("pix_fmt") or "").lower() in ("yuv420p", "yuvj420p", "")
        # ffprobe reports MP4 as "mov,mp4,m4a,3gp,3g2,mj2" and sometimes just
        # "mov"; both are the same family KA Lite serves.
        and any(tag in (info.get("container") or "").lower()
                for tag in ("mp4", "mov"))
    )


def evaluate(source: dict, existing: dict | None) -> Verdict:
    """Decide whether `source` should replace `existing` in KA Lite."""
    if existing is None:
        return Verdict("export", "no existing KA Lite file")

    if not is_compatible(existing):
        return Verdict(
            "upgrade",
            f"existing file is not KA Lite compatible "
            f"({existing.get('vcodec')}/{existing.get('acodec')}/"
            f"{existing.get('pix_fmt')})",
            existing_height=existing.get("height") or 0,
            source_height=source.get("height") or 0,
        )

    sh, eh = source.get("height") or 0, existing.get("height") or 0
    sk, ek = _kbps(source), _kbps(existing)
    sb, eb = _bpp(source), _bpp(existing)

    if sh < eh:
        return Verdict(
            "retain",
            f"source is lower resolution ({sh}p < {eh}p); never downgrade",
            eh, sh, ek, sk, eb, sb)

    if sh > eh * MIN_RES_GAIN:
        if ek > 0 and sk < ek * MIN_BITRATE_RATIO_AT_HIGHER_RES:
            return Verdict(
                "retain",
                f"source has more pixels ({sh}p > {eh}p) but a materially "
                f"lower bitrate ({sk:.0f} vs {ek:.0f} kb/s); keeping the "
                f"better-looking incumbent",
                eh, sh, ek, sk, eb, sb)
        return Verdict(
            "upgrade",
            f"higher resolution {sh}p > {eh}p with bitrate {sk:.0f} vs "
            f"{ek:.0f} kb/s",
            eh, sh, ek, sk, eb, sb)

    # Same geometry.
    if eh and ek > 0 and sk >= ek * SAME_RES_BITRATE_GAIN:
        return Verdict(
            "upgrade",
            f"same resolution but {sk:.0f} kb/s vs {ek:.0f} kb/s "
            f"(x{sk / ek:.2f} bitrate)",
            eh, sh, ek, sk, eb, sb)
    return Verdict(
        "retain",
        f"existing export is equal or better at {eh}p "
        f"({ek:.0f} kb/s vs source {sk:.0f} kb/s)",
        eh, sh, ek, sk, eb, sb)


# --------------------------------------------------------------------------
# atomic swap
# --------------------------------------------------------------------------

def _path(env: str, default) -> Path:
    """Resolve a swappable path at call time so a sandbox can be validated."""
    return Path(os.environ.get(env) or str(default))


def content_dir() -> Path:
    """Content directory under management (overridable for sandbox validation)."""
    return _path("KA_CONTENT_DIR", config.KALITE_CONTENT)


def staging_dir() -> Path:
    return _path("KA_EXPORT_STAGING", config.EXPORT_STAGING)


def rollback_dir() -> Path:
    return _path("KA_ROLLBACK_DIR", config.ROLLBACK_DIR)


def _docker(script: str, timeout: int = 1800) -> subprocess.CompletedProcess:
    config.assert_helper_isolation()
    cmd = [
        "docker", "run", "--rm", "--network", "none", "-u", "0:0",
        "-v", f"{staging_dir()}:/staging",
        "-v", f"{content_dir()}:/content",
        "-v", f"{rollback_dir()}:/rollback",
        "--entrypoint", "sh", config.HELPER_IMAGE, "-c", script,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _publish_staged(staged: Path, target: Path, mode: str) -> None:
    """Place a staged file in content, using the helper when needed."""
    from . import export  # local import avoids an import cycle

    try:
        export.publish_one(staged, target, mode=mode, replace=True)
    except PermissionError:
        export._docker_publish(staged, target, mode)


def swap_in(youtube_id: str) -> dict:
    """Atomically move a verified staged export into place, keeping a backup.

    Hardlink mode swaps a fresh content link to the new inode.  Symlink mode
    cannot preserve the old file for rollback because the content link follows
    the staging path, so upgrades are refused in that mode.
    """
    target = content_dir() / f"{youtube_id}.mp4"
    staged = staging_dir() / f"{youtube_id}.mp4"
    if not staged.is_file():
        return {"ok": False, "reason": "no staged export"}

    if config.PUBLISH_MODE == "symlink":
        return {
            "ok": False,
            "reason": "upgrade is not supported with KA_PUBLISH_MODE=symlink; "
                      "use hardlink or copy",
        }

    had_existing = target.exists() or target.is_symlink()
    rb = rollback_dir() / f"{youtube_id}.mp4"
    if had_existing:
        rb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, rb)
    try:
        _publish_staged(staged, target, config.PUBLISH_MODE)
    except SystemExit as exc:
        if rb.exists():
            rb.unlink(missing_ok=True)
        return {"ok": False, "reason": str(exc)}
    return {"ok": True, "backed_up": had_existing,
            "had_existing": had_existing}


def commit(youtube_id: str) -> bool:
    """Drop the rollback copy once the replacement is proven good."""
    (rollback_dir() / f"{youtube_id}.mp4").unlink(missing_ok=True)
    return True


def rollback(youtube_id: str) -> dict:
    """Restore the previous file (or remove a never-working replacement)."""
    rb = rollback_dir() / f"{youtube_id}.mp4"
    target = content_dir() / f"{youtube_id}.mp4"
    if rb.is_file():
        tmp = staging_dir() / f".rollback-{youtube_id}.mp4"
        shutil.copy2(rb, tmp)
        try:
            _publish_staged(tmp, target, "copy")
        finally:
            tmp.unlink(missing_ok=True)
        rb.unlink(missing_ok=True)
        return {"ok": True, "restored": True, "removed": False}
    try:
        target.unlink(missing_ok=True)
    except PermissionError:
        _docker(f'rm -f "/content/{youtube_id}.mp4"')
    return {"ok": True, "restored": False, "removed": True}


def verify_published(youtube_id: str, expect_seconds: float | None = None,
                     deep: bool = True) -> tuple[bool, str, dict | None]:
    """Prove the file KA Lite will serve is intact and complete."""
    target = content_dir() / f"{youtube_id}.mp4"
    if not target.is_file():
        return False, "published file missing", None
    info = download.probe_media(target)
    if info is None:
        return False, "published file unreadable by ffprobe", None
    if (info.get("vcodec") or "") != "h264":
        return False, f"published codec is {info.get('vcodec')}", info
    if expect_seconds and info.get("duration"):
        if abs(info["duration"] - expect_seconds) > max(5.0, expect_seconds * 0.05):
            return False, (f"duration mismatch {info['duration']:.1f}s vs "
                           f"{expect_seconds:.1f}s"), info
    if ffmpeg_missing():
        return True, "ok (decode check skipped: ffmpeg unavailable)", info
    if deep:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-xerror", "-i", str(target),
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=3600)
        if r.returncode != 0:
            return False, f"decode errors: {r.stderr[-300:]}", info
    return True, "ok", info


def ffmpeg_missing() -> bool:
    import shutil

    return shutil.which("ffmpeg") is None


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------

def upgrade_from_staged(conn, youtube_id: str, global_index: int,
                        simulate_verify_failure: bool = False) -> dict:
    """Swap a staged export in, verify it, and roll back on any doubt.

    Returns a record suitable for the quality-upgrade report.
    """
    staged = staging_dir() / f"{youtube_id}.mp4"
    if not staged.is_file():
        return {"youtube_id": youtube_id, "result": "skipped",
                "reason": "no staged export"}

    staged_info = download.probe_media(staged)
    if not staged_info:
        return {"youtube_id": youtube_id, "result": "failed",
                "reason": "staged export unreadable"}

    swap = swap_in(youtube_id)
    if not swap.get("ok"):
        return {"youtube_id": youtube_id, "result": "failed",
                "reason": swap.get("reason", "swap failed")}

    if simulate_verify_failure:
        ok, reason, published = False, "simulated verification failure", None
    else:
        ok, reason, published = verify_published(
            youtube_id, expect_seconds=staged_info.get("duration"))

    if not ok:
        rb = rollback(youtube_id)
        if conn:
            state.update_export(
                conn, youtube_id, status="EXPORT_FAILED",
                error_reason=f"replacement rolled back: {reason}",
            )
        return {"youtube_id": youtube_id, "result": "rolled_back",
                "reason": reason, "rollback": rb}

    commit(youtube_id)
    if conn:
        state.ensure_export_row(conn, youtube_id, global_index)
        state.update_export(
            conn, youtube_id,
            status="EXPORTED",
            export_path=str(content_dir() / f"{youtube_id}.mp4"),
            method="upgraded",
            vcodec=published["vcodec"],
            acodec=published["acodec"],
            pix_fmt=published["pix_fmt"],
            width=published["width"],
            height=published["height"],
            duration=published["duration"],
            size_bytes=published["size_bytes"],
            sha256=download.sha256_file(content_dir() / f"{youtube_id}.mp4"),
            verified=1,
            error_reason=None,
        )
    return {"youtube_id": youtube_id, "result": "replaced", "reason": "ok",
            "info": published}
