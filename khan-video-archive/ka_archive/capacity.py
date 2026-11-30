"""Storage-capacity management.

Two independent filesystems matter and are checked separately:

  * the master archive (ZFS dataset holding the canonical media), and
  * the KA Lite export filesystem, which may be a different device.

A reserve is always kept free.  The mission's default is the *greater* of 5% of
the filesystem's usable capacity and 100 GiB for the master archive; the KA Lite
filesystem uses its own smaller floor because it holds derived, replaceable
exports.  Both can be overridden by the owner via environment variables or CLI
flags -- the pipeline never lowers a reserve on its own authority.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

from . import config

GIB = 1024 ** 3
MIB = 1024 ** 2

DEFAULT_ARCHIVE_MIN_GIB = 100
DEFAULT_ARCHIVE_PCT = 0.05
DEFAULT_KALITE_MIN_GIB = 20
DEFAULT_KALITE_PCT = 0.05

# Conservative per-video estimate used when the database has no size metadata.
DEFAULT_ESTIMATE_BYTES = 200 * MIB
# yt-dlp needs room for the separate video and audio streams before merging.
MERGE_HEADROOM_FACTOR = 2.0


@dataclass
class FsStats:
    path: str
    total: int
    used: int
    free: int
    inode_total: int
    inode_free: int
    reserve: int
    reserve_source: str

    @property
    def available_after_reserve(self) -> int:
        return self.free - self.reserve

    @property
    def inodes_ok(self) -> bool:
        # btrfs reports zero inodes (dynamic allocation), so the check only
        # applies where the filesystem exposes a finite inode table.
        return True if self.inode_total == 0 else self.inode_free > 1000

    @property
    def ok(self) -> bool:
        return self.available_after_reserve > 0 and self.inodes_ok

    @property
    def free_gib(self) -> float:
        return self.free / GIB

    @property
    def total_gib(self) -> float:
        return self.total / GIB

    @property
    def used_pct(self) -> float:
        return (self.used / self.total * 100.0) if self.total else 0.0

    @property
    def reserve_gib(self) -> float:
        return self.reserve / GIB

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "total_bytes": self.total,
            "total_gib": round(self.total_gib, 2),
            "used_bytes": self.used,
            "used_gib": round(self.used / GIB, 2),
            "used_pct": round(self.used_pct, 2),
            "free_bytes": self.free,
            "free_gib": round(self.free_gib, 2),
            "reserve_bytes": self.reserve,
            "reserve_gib": round(self.reserve_gib, 2),
            "reserve_rule": self.reserve_source,
            "available_after_reserve_bytes": self.available_after_reserve,
            "available_after_reserve_gib": round(
                self.available_after_reserve / GIB, 2),
            "inode_total": self.inode_total,
            "inode_free": self.inode_free,
            "inodes_ok": self.inodes_ok,
            "can_accept_more": self.ok,
        }


def _reserve_for(total: int, pct: float, min_gib: int, override_gib: float | None,
                 label: str) -> tuple[int, str]:
    if override_gib is not None:
        return int(override_gib * GIB), f"owner override {override_gib} GiB"
    by_pct = int(total * pct)
    by_min = int(min_gib * GIB)
    if by_pct >= by_min:
        return by_pct, f"{int(pct * 100)}% of {total / GIB:.1f} GiB capacity"
    return by_min, f"{min_gib} GiB floor ({label})"


def stats(path, reserve_gib: float | None = None, pct: float | None = None,
          min_gib: int | None = None, label: str = "archive") -> FsStats:
    p = str(path)
    usage = shutil.disk_usage(p)
    try:
        st = os.statvfs(p)
        inode_total, inode_free = st.f_files, st.f_favail
    except OSError:
        inode_total = inode_free = 0
    reserve, source = _reserve_for(
        usage.total,
        DEFAULT_ARCHIVE_PCT if pct is None else pct,
        (DEFAULT_ARCHIVE_MIN_GIB if label == "archive" else DEFAULT_KALITE_MIN_GIB)
        if min_gib is None else min_gib,
        reserve_gib,
        label,
    )
    return FsStats(
        path=p,
        total=usage.total,
        used=usage.used,
        free=usage.free,
        inode_total=inode_total,
        inode_free=inode_free,
        reserve=reserve,
        reserve_source=source,
    )


SETTINGS_FILE = config.METADATA / "archive-settings.json"


def load_settings() -> dict:
    """Owner decisions that must survive outside a shell environment.

    The worker runs under systemd with its own environment; an operator
    running `ka_archive status` in a plain shell must see the *same* reserve,
    otherwise the reported headroom is misleading.  A small committed JSON
    file is the single source of truth; environment variables and CLI flags
    override it for one invocation.
    """
    import json

    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}


def save_settings(**updates) -> dict:
    import json

    data = load_settings()
    data.update({k: v for k, v in updates.items() if v is not None})
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(SETTINGS_FILE)
    return data


def _resolve(reserve_gib, env_name, settings_key):
    if reserve_gib is not None:
        return reserve_gib
    env = os.environ.get(env_name)
    if env:
        return float(env)
    val = load_settings().get(settings_key)
    return float(val) if val is not None else None


def archive_stats(reserve_gib: float | None = None) -> FsStats:
    return stats(config.MASTER_ARCHIVE,
                 reserve_gib=_resolve(reserve_gib, "KA_ARCHIVE_RESERVE_GIB",
                                      "archive_reserve_gib"),
                 label="archive")


def kalite_stats(reserve_gib: float | None = None) -> FsStats:
    return stats(config.KALITE_CONTENT,
                 reserve_gib=_resolve(reserve_gib, "KA_KALITE_RESERVE_GIB",
                                      "kalite_reserve_gib"),
                 label="kalite")


def estimate_need(remote_size: int | None) -> int:
    """Bytes needed to fetch and merge one video, conservatively."""
    base = int(remote_size or 0)
    if base <= 0:
        base = DEFAULT_ESTIMATE_BYTES
    return max(int(base * MERGE_HEADROOM_FACTOR), 50 * MIB)


def can_start_next(remote_size: int | None,
                   archive: FsStats | None = None,
                   kalite: FsStats | None = None) -> tuple[bool, str]:
    """Decide whether the next download may begin."""
    a = archive or archive_stats()
    k = kalite or kalite_stats()
    need = estimate_need(remote_size)
    if not a.ok:
        return False, (
            f"master archive below reserve: {a.free_gib:.1f} GiB free, "
            f"reserve {a.reserve_gib:.1f} GiB "
            f"({a.reserve_source}); need {need / MIB:.0f} MiB")
    if a.available_after_reserve < need:
        return False, (
            f"master archive headroom {a.available_after_reserve / MIB:.0f} MiB "
            f"< next video estimate {need / MIB:.0f} MiB")
    if not k.ok:
        return False, (
            f"KA Lite export filesystem below reserve: {k.free_gib:.1f} GiB "
            f"free, reserve {k.reserve_gib:.1f} GiB ({k.reserve_source})")
    # A published export is roughly comparable to the source it derives from.
    if k.available_after_reserve < need:
        return False, (
            f"KA Lite export headroom {k.available_after_reserve / MIB:.0f} MiB "
            f"< next export estimate {need / MIB:.0f} MiB")
    return True, "ok"


def report() -> dict:
    a = archive_stats()
    k = kalite_stats()
    return {"master_archive": a.as_dict(), "kalite_export": k.as_dict()}


def format_report() -> str:
    a = archive_stats()
    k = kalite_stats()
    lines = [
        "STORAGE CAPACITY REPORT",
        "",
        "master archive (canonical media)",
        f"  path            : {a.path}",
        f"  capacity        : {a.total_gib:,.1f} GiB",
        f"  used            : {a.used / GIB:,.1f} GiB ({a.used_pct:.1f}%)",
        f"  free (usable)   : {a.free_gib:,.1f} GiB",
        f"  reserved        : {a.reserve_gib:,.1f} GiB ({a.reserve_source})",
        f"  headroom        : "
        f"{max(0, a.available_after_reserve) / GIB:,.1f} GiB",
        f"  inodes free     : {a.inode_free:,}",
        f"  can accept more : {'yes' if a.ok else 'NO'}",
        "",
        "KA Lite export filesystem",
        f"  path            : {k.path}",
        f"  capacity        : {k.total_gib:,.1f} GiB",
        f"  used            : {k.used / GIB:,.1f} GiB ({k.used_pct:.1f}%)",
        f"  free (usable)   : {k.free_gib:,.1f} GiB",
        f"  reserved        : {k.reserve_gib:,.1f} GiB ({k.reserve_source})",
        f"  headroom        : "
        f"{max(0, k.available_after_reserve) / GIB:,.1f} GiB",
        f"  can accept more : {'yes' if k.ok else 'NO'}",
    ]
    return "\n".join(lines)


def write_report(report_dir=None) -> tuple:
    """Write the capacity snapshot (txt + json) and return the paths."""
    import json
    from pathlib import Path

    d = Path(report_dir or config.METADATA)
    d.mkdir(parents=True, exist_ok=True)
    txt = d / "storage-capacity-report.txt"
    js = d / "storage-capacity-report.json"
    for target, body in ((txt, format_report()), (js, json.dumps(report(), indent=2))):
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(body + "\n", encoding="utf-8")
        tmp.replace(target)
    return txt, js


def write_halt_report(reason: str, report_dir=None):
    """Record why the worker stopped.  Separate file so a later capacity
    snapshot cannot erase the reason a run halted."""
    from pathlib import Path

    d = Path(report_dir or config.METADATA)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "storage-halt-report.txt"
    body = [
        format_report(),
        "",
        f"halt reason: {reason}",
        f"recorded: {__import__('ka_archive.state', fromlist=['state']).now()}",
        "",
        "The worker stops before violating a reserve. Progress is preserved in",
        f"{config.STATE_DB}; rerun `python3 -m ka_archive run` to resume once",
        "capacity allows. Reserves can be adjusted by their owner with",
        "KA_ARCHIVE_RESERVE_GIB / KA_KALITE_RESERVE_GIB or --archive-reserve-gib.",
    ]
    tmp = p.with_suffix(".txt.tmp")
    tmp.write_text("\n".join(body) + "\n", encoding="utf-8")
    tmp.replace(p)
    return p
