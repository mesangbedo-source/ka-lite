#!/usr/bin/env python3
"""Reclaim duplicate space without deleting any path (reflink or hardlink).

Strategies
----------
--mode reflink (default)
    ZFS block cloning via the FICLONE ioctl.  The duplicate's blocks are shared
    so the space is released, but the file keeps its own inode: writing or
    deleting one path does not affect the other.  Preserves the independence of
    backup copies, which hardlinking destroys.

--mode hardlink (legacy)
    Both paths become one inode.  Same space saving, no special support, but a
    write through one path is visible through all.

What neither mode does
----------------------
+ every path still exists and still resolves to identical content
+ nothing is deleted, moved or renamed
+ no file content is modified
- both only work within one filesystem / ZFS dataset
- reflinked copies share blocks: they are NOT physically independent backups.
  A pool-level failure or an administrative mistake affects both.

Safety model
------------
1. Group by exact size -> cheap head+tail fingerprint -> full SHA-256.
2. Each file's identity (dev, inode, size, mtime_ns) is captured at hash time
   and re-checked immediately before replacement.  A file whose identity moved
   is skipped, never replaced.
3. Non-regular files, multiply-linked files, files held open by a process,
   recently-modified files, and excluded paths are never touched.
4. The clone is built as a unique 0600 temporary in the destination directory,
   content-verified, given the original metadata, fsynced, then moved into place
   with a same-directory atomic rename plus a directory fsync.
5. Every outcome is appended to a JSONL journal (fsync per record); --resume
   skips pairs already recorded as replaced.

Default is a dry run.  Pass --apply to replace.

Usage
-----
    python3 dedupe-hardlink.py --root /srv/ka-lite/content --target-gib 50 --dry-run
    python3 dedupe-hardlink.py --root /srv/ka-lite/content --target-gib 50 --apply
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import stat as statmod
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

MIN_SIZE = 5 * 1024 * 1024
PARTIAL_BYTES = 4 * 1024 * 1024
SKIP_DIRS = {".git", ".staging", "__pycache__", "#recycle", ".Trash-1000",
             ".cache", "node_modules", ".daedalus"}
DEFAULT_EXCLUDE_SUBSTR = (
    "/.local/share/containers/", "/deluge/state/", "/qBittorrent/",
    "/.staging/", "/temp/.reflink", "/temp/.dedupe", "/temp/.rt", "/temp/.sb",
)
DEFAULT_EXCLUDE_SUFFIX = (
    ".part", ".!qb", ".crdownload", ".partial", ".tmp", ".lock",
    ".qcow2", ".raw", ".vmdk", ".vdi", ".sqlite", ".sqlite-wal",
    ".sqlite-shm", ".db", ".log",
)
FICLONE = 0x40049409
GIB = 1024 ** 3


def log(msg: str) -> None:
    try:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)
    except UnicodeEncodeError:
        sys.stdout.write(
            f"[{time.strftime('%H:%M:%S')}] "
            + msg.encode("utf-8", "surrogateescape").decode(
                "utf-8", "backslashreplace") + "\n")
        sys.stdout.flush()


# --------------------------------------------------------------------------
# digests and file identity
# --------------------------------------------------------------------------

def _safe(s: str) -> str:
    """Surrogate-safe form of a path for SQLite TEXT columns."""
    if not s:
        return s
    return s.encode("utf-8", "surrogateescape").decode("utf-8",
                                                        "backslashreplace")


def sha256_fd(fd: int, chunk: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        buf = os.read(fd, chunk)
        if not buf:
            break
        h.update(buf)
    return h.hexdigest()


def partial_digest(fd: int, size: int) -> str:
    h = hashlib.sha256()
    h.update(str(size).encode())
    os.lseek(fd, 0, os.SEEK_SET)
    h.update(os.read(fd, PARTIAL_BYTES))
    if size > PARTIAL_BYTES:
        os.lseek(fd, max(PARTIAL_BYTES, size - PARTIAL_BYTES), os.SEEK_SET)
        h.update(os.read(fd, PARTIAL_BYTES))
    return h.hexdigest()


@dataclass(frozen=True)
class Ident:
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int = 0

    @classmethod
    def of_stat(cls, st) -> "Ident":
        return cls(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
                   st.st_ctime_ns)

    @classmethod
    def of_path(cls, p: Path) -> "Ident":
        return cls.of_stat(os.lstat(p))

    def describe(self) -> str:
        return (f"dev={self.dev} ino={self.ino} size={self.size} "
                f"mtime_ns={self.mtime_ns} ctime_ns={self.ctime_ns}")


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# --------------------------------------------------------------------------
# environment probes
# --------------------------------------------------------------------------

def dataset_map() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    try:
        r = subprocess.run(["zfs", "list", "-H", "-p", "-o", "name,mountpoint"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) != 2:
                    continue
                name, mp = parts
                if mp in ("none", "-", "legacy"):
                    continue
                out.append((mp.rstrip("/") or "/", name))
    except (OSError, subprocess.SubprocessError):
        pass
    out.sort(key=lambda t: len(t[0]), reverse=True)
    return out


def dataset_of(path: Path, dmap) -> str | None:
    p = str(path)
    for mp, name in dmap:
        if mp == "/" or p == mp or p.startswith(mp + "/"):
            return name
    return None


def open_paths() -> set[str]:
    seen: set[str] = set()
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return seen
    for pid in pids:
        d = f"/proc/{pid}/fd"
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for fd in names:
            try:
                t = os.readlink(f"{d}/{fd}")
            except OSError:
                continue
            if t.startswith("/"):
                seen.add(t.split(" (deleted)")[0])
    return seen


def zpool_get(pool: str, props: str) -> dict:
    out = {}
    for prop in props.split(","):
        try:
            r = subprocess.run(["zpool", "get", "-H", "-o", "value", prop, pool],
                               capture_output=True, text=True, timeout=30)
            out[prop] = r.stdout.strip() if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            out[prop] = None
    return out


def zpool_capacity(pool: str) -> dict:
    try:
        r = subprocess.run(
            ["zpool", "list", "-p", "-H", "-o", "allocated,free,capacity", pool],
            capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            a, f, c = r.stdout.strip().split("\t")
            return {"allocated": int(a), "free": int(f), "capacity": c}
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return {}


def ensure_free_space(cap: dict, min_free_gib: float,
                      apply_mode: bool) -> tuple[bool, str]:
    """Refuse to start a batch that could exhaust the pool.

    Block cloning allocates almost nothing for the temporary file, but a pool
    this full must never be pushed to zero by an unattended tool.
    """
    if not apply_mode:
        return True, "dry run"
    free = cap.get("free")
    if free is None:
        return True, "free space unknown"
    need = int(min_free_gib * GIB)
    if free < need:
        return False, (f"pool has {free / GIB:.2f} GiB free, below the "
                       f"{min_free_gib:g} GiB minimum")
    return True, f"{free / GIB:.2f} GiB free (>= {min_free_gib:g} GiB)"


def pool_healthy(pool: str) -> tuple[bool, str]:
    try:
        r = subprocess.run(["zpool", "status", "-x", pool],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"zpool status failed: {exc}"
    text = (r.stdout or "") + (r.stderr or "")
    low = text.lower()
    for bad in ("degraded", "faulted", "suspended", "unavailable",
                "permanent errors", "too many errors"):
        if bad in low:
            return False, f"pool reports '{bad}': {text.strip()[:300]}"
    return True, "pool healthy"


# --------------------------------------------------------------------------
# journal
# --------------------------------------------------------------------------

class Journal:
    def __init__(self, path: Path | None, resume: bool):
        self.done: set[tuple[str, str]] = set()
        self._fh = None
        if path and resume and path.is_file():
            for line in path.read_text(encoding="utf-8",
                                       errors="surrogateescape").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("status") in ("reflinked", "linked"):
                    self.done.add((rec.get("keeper", ""), rec.get("target", "")))
            log(f"resume: {len(self.done):,} completed replacement(s) already journaled")
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            # If a crash left a partial record with no trailing newline, isolate
            # it on its own (unparseable, skipped) line so the next append is
            # not glued onto it and lost.
            if path.is_file() and path.stat().st_size > 0:
                with path.open("rb") as fh:
                    fh.seek(-1, os.SEEK_END)
                    needs_nl = fh.read(1) != b"\n"
                if needs_nl:
                    with path.open("ab") as fh:
                        fh.write(b"\n")
                        fh.flush()
                        os.fsync(fh.fileno())
            # surrogateescape round-trips filenames that are not valid UTF-8
            # (common on archives written from other filesystems) instead of
            # aborting the whole run on one odd name.
            self._fh = path.open("a", encoding="utf-8",
                                 errors="surrogateescape")

    def append(self, rec: dict) -> None:
        if not self._fh:
            return
        self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self) -> None:
        if self._fh:
            self._fh.close()


# --------------------------------------------------------------------------
# scan and verification
# --------------------------------------------------------------------------

@dataclass
class Scan:
    by_size: dict[int, list[Path]] = field(default_factory=lambda: defaultdict(list))
    considered: int = 0
    skipped: list[dict] = field(default_factory=list)


def is_excluded(p: Path, substrs, suffixes) -> str | None:
    s = str(p)
    for x in substrs:
        if x in s:
            return f"excluded path ({x})"
    for suf in suffixes:
        if s.endswith(suf):
            return f"excluded suffix ({suf})"
    return None


def walk(root: Path, min_size: int, substrs, suffixes, open_set: set[str],
         max_age_minutes: float) -> Scan:
    res = Scan()
    now = time.time()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            p = Path(dirpath) / name
            try:
                st = p.lstat()
            except OSError:
                continue
            if not statmod.S_ISREG(st.st_mode):
                continue
            if st.st_size < min_size:
                continue
            if st.st_nlink > 1:
                res.skipped.append({"reason": "already multiply-linked",
                                    "path": str(p)})
                continue
            why = is_excluded(p, substrs, suffixes)
            if why:
                res.skipped.append({"reason": why, "path": str(p)})
                continue
            if str(p) in open_set:
                res.skipped.append({"reason": "held open by a process",
                                    "path": str(p)})
                continue
            if max_age_minutes and (now - st.st_mtime) < max_age_minutes * 60:
                res.skipped.append(
                    {"reason": f"modified within {max_age_minutes:g} min",
                     "path": str(p)})
                continue
            res.by_size[st.st_size].append(p)
            res.considered += 1
    log(f"considered {res.considered:,} files; skipped {len(res.skipped):,}")
    return res


@dataclass
class Group:
    digest: str
    size: int
    dataset: str
    members: list[tuple[Path, Ident]]

    @property
    def gain(self) -> int:
        return self.size * (len(self.members) - 1)


def verified_groups(by_size, dmap, target_bytes, budget_seconds, stats,
                    journal_paths=None, cache=None):
    candidates = [(s, p) for s, p in by_size.items() if len(p) > 1]
    stats.setdefault("failed_by_size", {})
    stats["size_collision_groups"] = len(candidates)
    stats["size_collision_upper_bound"] = sum((len(p) - 1) * s
                                              for s, p in candidates)
    candidates.sort(key=lambda sp: (len(sp[1]) - 1) * sp[0], reverse=True)
    log(f"{len(candidates):,} size-collision groups, upper bound "
        f"{stats['size_collision_upper_bound'] / GIB:.1f} GiB")

    t0 = time.time()
    gained = 0
    for size, paths in candidates:
        if gained >= target_bytes:
            return
        if budget_seconds and time.time() - t0 > budget_seconds:
            stats["budget_exhausted"] = True
            log("time budget reached; stopping discovery")
            return

        if journal_paths and all(str(p) in journal_paths for p in paths):
            # Every file in this size bucket has already been verified in a
            # previous run; re-hashing it would be pure I/O for no new result.
            stats["buckets_skipped_resume"] = stats.get(
                "buckets_skipped_resume", 0) + 1
            continue

        # Bucket-level completion, keyed by membership fingerprint so that
        # adding or removing a file of this size invalidates it.
        bucket_fp = None
        if cache is not None:
            idents = []
            for p in paths:
                try:
                    st = p.lstat()
                except OSError:
                    continue
                idents.append((st.st_dev, st.st_ino, st.st_size,
                               st.st_mtime_ns, st.st_ctime_ns))
            bucket_fp = cache.bucket_fingerprint(idents)
            if cache.bucket_done(size, bucket_fp):
                stats["buckets_skipped_cache"] = stats.get(
                    "buckets_skipped_cache", 0) + 1
                continue

        buckets: dict[str, list[Path]] = defaultdict(list)
        for p in paths:
            try:
                fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError as exc:
                stats["unreadable"] += 1
                stats["notes"].append({"path": str(p), "reason": str(exc)})
                continue
            try:
                pd = partial_digest(fd, size)
            except OSError:
                stats["unreadable"] += 1
                os.close(fd)
                continue
            os.close(fd)
            buckets[pd].append(p)
        stats["partial_buckets"] += len(buckets)

        for bucket in buckets.values():
            if len(bucket) < 2:
                continue
            by_hash: dict[str, list[tuple[Path, Ident]]] = defaultdict(list)
            for p in bucket:
                try:
                    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
                except OSError:
                    stats["unreadable"] += 1
                    continue
                try:
                    st_fd = os.fstat(fd)
                    ident = Ident.of_stat(st_fd)
                    digest = None
                    if cache is not None:
                        digest = cache.digest_for(
                            st_fd.st_dev, st_fd.st_ino, st_fd.st_size,
                            st_fd.st_mtime_ns, st_fd.st_ctime_ns)
                    if digest is None:
                        digest = sha256_fd(fd)
                        if cache is not None:
                            cache.put_digest(
                                st_fd.st_dev, st_fd.st_ino, st_fd.st_size,
                                st_fd.st_mtime_ns, st_fd.st_ctime_ns, digest)
                except OSError as exc:
                    stats["hash_failures"] += 1
                    stats["notes"].append({"path": str(p),
                                           "reason": f"hash failed: {exc}"})
                    os.close(fd)
                    continue
                os.close(fd)
                by_hash[digest].append((p, ident))

            for digest, members in by_hash.items():
                if len(members) < 2:
                    continue
                per_ds: dict[str | None, list[tuple[Path, Ident]]] = defaultdict(list)
                for p, ident in members:
                    per_ds[dataset_of(p, dmap)].append((p, ident))
                if len(per_ds) > 1:
                    stats["dataset_splits"] += 1
                    stats["notes"].append({
                        "reason": "duplicate group spans datasets; split",
                        "datasets": [str(k) for k in per_ds],
                        "paths": [str(p) for p, _ in members],
                    })
                for ds, grp in per_ds.items():
                    if len(grp) < 2:
                        stats["dataset_orphans"] += 1
                        continue
                    grp.sort(key=lambda pi: (pi[1].mtime_ns, str(pi[0])))
                    gained += size * (len(grp) - 1)
                    stats["verified_groups"] += 1
                    stats["verified_reclaimable_bytes"] += size * (len(grp) - 1)
                    stats["verified_files"] += len(grp)
                    yield Group(digest, size, ds or "?", grp)
                    if gained >= target_bytes:
                        return

        # Every group of this size has been handed to the caller.  If nothing
        # failed for this size, the bucket is complete and can be skipped on a
        # future run without re-reading any of its files.
        if cache is not None and bucket_fp and not stats["failed_by_size"].get(size):
            cache.mark_bucket(size, bucket_fp, len(paths), "done")


# --------------------------------------------------------------------------
# replacement
# --------------------------------------------------------------------------

def copy_xattrs(src: Path, dst: Path) -> tuple[int, str | None]:
    try:
        names = os.listxattr(src)
    except OSError as exc:
        return 0, f"listxattr failed: {exc}"
    n = 0
    for name in names:
        try:
            val = os.getxattr(src, name)
            os.setxattr(dst, name, val)
            n += 1
        except OSError as exc:
            return n, f"{name}: {exc}"
    return n, None


def replace_with_clone(keeper: Path, target: Path, expected_digest: str,
                       expected_ident: Ident, mode: str) -> dict:
    rec: dict = {"keeper": str(keeper), "target": str(target), "mode": mode,
                 "sha256": expected_digest, "size": expected_ident.size}

    # identity re-check: nothing destructive has happened yet
    try:
        cur = Ident.of_path(target)
    except OSError as exc:
        rec.update(status="skipped", reason=f"target vanished: {exc}")
        return rec
    if cur != expected_ident:
        rec.update(status="skipped",
                   reason=f"target changed since hashing (was "
                          f"{expected_ident.describe()}, now {cur.describe()})")
        return rec
    try:
        kst = keeper.lstat()
    except OSError as exc:
        rec.update(status="skipped", reason=f"keeper vanished: {exc}")
        return rec
    if not statmod.S_ISREG(kst.st_mode) or kst.st_size != cur.size:
        rec.update(status="skipped", reason="keeper is not a matching regular file")
        return rec

    rec["target_inode_before"] = cur.ino
    rec["keeper_inode"] = kst.st_ino

    if mode == "hardlink":
        tmp = target.with_name(f".{target.name}.dedupe{os.getpid()}.linktmp")
        try:
            if tmp.exists():
                tmp.unlink()
            os.link(keeper, tmp)
            os.replace(tmp, target)
            after = target.lstat()
            if after.st_ino != kst.st_ino:
                rec.update(status="failed", reason="post-link inode mismatch")
                return rec
            fsync_dir(target.parent)
            rec.update(status="linked", target_inode_after=after.st_ino)
            return rec
        except OSError as exc:
            rec.update(status="failed", reason=f"hardlink failed: {exc}")
            if tmp.exists():
                tmp.unlink()
            return rec

    tmp = target.with_name(f".{target.name}.dedupe{os.getpid()}.tmp")
    src_fd = dst_fd = -1
    try:
        if tmp.exists():
            tmp.unlink()
        src_fd = os.open(keeper, os.O_RDONLY | os.O_NOFOLLOW)
        # O_RDWR: FICLONE needs write access, and the clone is then re-read to
        # verify its content before it is moved into place.
        dst_fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            fcntl.ioctl(dst_fd, FICLONE, src_fd)
        except OSError as exc:
            rec.update(
                status="skipped",
                reason=("block cloning unsupported here: "
                        f"{exc.strerror}") if exc.errno in (
                    errno.EOPNOTSUPP, errno.ENOTTY, errno.EXDEV, errno.EINVAL)
                else f"FICLONE failed: {exc}")
            return rec

        got = sha256_fd(dst_fd)
        if got != expected_digest:
            rec.update(status="failed",
                       reason="clone content differs from verified digest")
            return rec
        rec["temp_sha256"] = got

        st_t = target.lstat()
        os.fchmod(dst_fd, statmod.S_IMODE(st_t.st_mode))
        try:
            os.fchown(dst_fd, st_t.st_uid, st_t.st_gid)
        except PermissionError:
            pass
        os.utime(dst_fd, ns=(st_t.st_atime_ns, st_t.st_mtime_ns))
        os.fsync(dst_fd)
        os.close(dst_fd)
        dst_fd = -1

        xn, xerr = copy_xattrs(target, tmp)
        rec["xattrs_copied"] = xn
        if xerr:
            rec["xattr_warning"] = xerr

        os.replace(tmp, target)
        fsync_dir(target.parent)

        st_a = target.lstat()
        if st_a.st_size != cur.size:
            rec.update(status="failed",
                       reason=f"size changed after replace: {st_a.st_size}")
            return rec
        if statmod.S_IMODE(st_a.st_mode) != statmod.S_IMODE(st_t.st_mode):
            rec.update(status="failed", reason="permission bits not preserved")
            return rec
        if st_a.st_mtime_ns != st_t.st_mtime_ns:
            rec.update(status="failed", reason="mtime not preserved")
            return rec
        rec["metadata_preserved"] = {
            "mode": oct(statmod.S_IMODE(st_a.st_mode)),
            "uid": st_a.st_uid, "gid": st_a.st_gid, "mtime_ns": st_a.st_mtime_ns,
        }
        rec.update(status="reflinked", target_inode_after=st_a.st_ino)
        return rec
    except OSError as exc:
        rec.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
        return rec
    finally:
        for fd in (src_fd, dst_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if tmp.exists() and rec.get("status") not in ("reflinked",):
            try:
                tmp.unlink()
            except OSError:
                pass


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=".")
    ap.add_argument("--target-gib", type=float, default=300.0)
    ap.add_argument("--mode", choices=("reflink", "hardlink"), default="reflink")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--manifest", default=None, help="aggregate JSON report")
    ap.add_argument("--journal", default=None, help="append-only JSONL journal")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--budget-seconds", type=float, default=None)
    ap.add_argument("--min-size-mib", type=float, default=MIN_SIZE / 1024 / 1024)
    ap.add_argument("--max-age-minutes", type=float, default=60.0)
    ap.add_argument("--exclude-substr", action="append", default=[])
    ap.add_argument("--stop-on-error", action="store_true")
    ap.add_argument("--continuous", action="store_true",
                    help="run until the eligible candidate set is exhausted, "
                         "with no byte target")
    ap.add_argument("--checkpoint-every", type=int, default=25,
                    help="log a checkpoint every N replacements in continuous mode")
    ap.add_argument("--cache", default=None,
                    help="persistent candidate cache (sqlite); default metadata/")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--min-free-gib", type=float, default=5.0,
                    help="refuse to apply when the pool has less free space")
    ap.add_argument("--pool", default="zpool-home")
    args = ap.parse_args(argv)

    apply_mode = bool(args.apply)
    root = Path(args.root).resolve()
    if not root.is_dir():
        raise SystemExit(f"not a directory: {root}")

    stats = {
        "size_collision_groups": 0, "size_collision_upper_bound": 0,
        "partial_buckets": 0, "verified_groups": 0, "verified_files": 0,
        "verified_reclaimable_bytes": 0, "hash_failures": 0, "unreadable": 0,
        "dataset_splits": 0, "dataset_orphans": 0, "budget_exhausted": False,
        "notes": [],
    }
    tally = defaultdict(int)

    healthy, why = pool_healthy(args.pool)
    if not healthy:
        raise SystemExit(f"refusing to run: {why}")
    log(f"preflight: {args.pool} {why}")

    cap0 = zpool_capacity(args.pool)
    cl0 = zpool_get(args.pool, "bcloneused,bclonesaved,bcloneratio")
    log(f"preflight: capacity={cap0} clone={cl0}")
    ok, msg = ensure_free_space(cap0, args.min_free_gib, apply_mode)
    if not ok:
        raise SystemExit(f"refusing to run: {msg}")
    log(f"preflight: free space {msg}")

    dmap = dataset_map()
    if not dmap:
        log("warning: could not read dataset list; dataset checks disabled")
    open_set = open_paths()
    log(f"preflight: {len(open_set):,} open paths excluded")

    substrs = list(DEFAULT_EXCLUDE_SUBSTR) + list(args.exclude_substr)
    scan = walk(root, int(args.min_size_mib * 1024 * 1024), substrs,
                DEFAULT_EXCLUDE_SUFFIX, open_set, args.max_age_minutes)
    if not scan.by_size:
        log("nothing to do")
        return 0

    cache = None
    if not args.no_cache:
        cache_path = Path(args.cache) if args.cache else (
            Path(args.journal).parent / "dedupe-cache.sqlite"
            if args.journal else None)
        if cache_path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from ka_archive.dedupe_cache import CandidateCache
            cache = CandidateCache(cache_path)
            if args.journal:
                seeded = cache.seed_from_journal(Path(args.journal))
                if seeded:
                    log(f"cache: imported {seeded:,} journaled pair(s)")
            log(f"cache: {cache_path} {cache.counts()}")

    journal = Journal(Path(args.journal) if args.journal else None, args.resume)
    journal_paths: set[str] = set()
    if args.journal:
        try:
            for line in Path(args.journal).read_text(
                    encoding="utf-8", errors="replace").splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                for k in ("keeper", "target"):
                    if r.get(k):
                        journal_paths.add(r[k])
        except OSError:
            pass
    if journal_paths:
        log(f"resume: {len(journal_paths):,} already-processed paths known")
    target = (float("inf") if args.continuous else int(args.target_gib * GIB))
    reclaimed = 0
    done_pairs = 0
    failures = 0

    try:
        # When resuming, discovery must not stop at the target: the first
        # `target` worth of verified candidates may already be journaled, and
        # stopping there would never reach the remaining work.  The loop below
        # stops on *actual* reclaimed bytes instead.
        discover_target = (float("inf")
                           if (apply_mode and (args.resume or args.continuous))
                           else target)
        for group in verified_groups(scan.by_size, dmap, discover_target,
                                     args.budget_seconds, stats,
                                     journal_paths, cache):
            if apply_mode and reclaimed >= target:
                log(f"target reached ({reclaimed / GIB:.2f} GiB); stopping batch")
                break
            keeper = group.members[0][0]
            for extra, ident in group.members[1:]:
                key = (str(keeper), str(extra))
                if key in journal.done:
                    done_pairs += 1
                    continue
                if apply_mode and reclaimed >= target:
                    break
                if apply_mode:
                    rec = replace_with_clone(keeper, extra, group.digest,
                                             ident, args.mode)
                else:
                    rec = {"keeper": str(keeper), "target": str(extra),
                           "mode": args.mode, "sha256": group.digest,
                           "size": group.size, "status": f"would-{args.mode}"}
                rec.update({
                    "dataset": group.dataset,
                    "free_bytes_at_start": cap0.get("free"),
                    "target_inode": ident.ino,
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                })
                journal.append(rec)
                if cache is not None:
                    cache.record_pair(
                        _safe(rec["keeper"]), _safe(rec["target"]), rec.get("sha256"),
                        rec.get("size"),
                        {"reflinked": "replaced", "linked": "replaced",
                         "failed": "failed"}.get(rec["status"], "skipped"))
                if rec["status"] == "failed":
                    stats["failed_by_size"][group.size] = (
                        stats["failed_by_size"].get(group.size, 0) + 1)
                tally[rec["status"]] += 1
                if args.continuous and args.checkpoint_every and \
                        tally.get("reflinked", 0) % args.checkpoint_every == 0:
                    cap = zpool_capacity(args.pool)
                    log(f"checkpoint: {tally.get('reflinked',0)} replacement(s), "
                        f"{reclaimed / GIB:.2f} GiB logical, "
                        f"{(cap.get('free') or 0) / GIB:.1f} GiB free, "
                        f"cache {cache.stats.as_dict() if cache else 'off'}")
                if rec["status"] in ("reflinked", "linked", f"would-{args.mode}"):
                    reclaimed += group.size
                elif rec["status"] == "failed":
                    failures += 1
                    log(f"  FAILED {extra}: {rec.get('reason')}")
                    if args.stop_on_error:
                        raise SystemExit(f"stopping on error: {rec.get('reason')}")
            log(f"group {group.digest[:12]} x{len(group.members)} "
                f"{group.size / GIB:.2f} GiB each -> {keeper.name}")
    finally:
        journal.close()

    cap1 = zpool_capacity(args.pool)
    cl1 = zpool_get(args.pool, "bcloneused,bclonesaved,bcloneratio")

    if cache is not None:
        cache.set_meta("last_run_utc", time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                     time.gmtime()))
        stats["cache"] = cache.stats.as_dict()
        stats["cache_rows"] = cache.counts()
        cache.close()

    mode = "APPLIED" if apply_mode else "DRY RUN"
    print()
    print(f"{mode}: [{args.mode}] {tally.get('reflinked', tally.get('would-reflink', 0)):,}"
          f" replacement(s), {reclaimed / GIB:.2f} GiB logical "
          f"(verified reclaimable {stats['verified_reclaimable_bytes'] / GIB:.2f} GiB)")
    if done_pairs:
        print(f"skipped {done_pairs:,} pair(s) already journaled (resume)")
    print(f"status tally: {dict(tally)}")
    print(f"capacity before: {cap0}")
    print(f"capacity after : {cap1}")
    print(f"clone before   : {cl0}")
    print(f"clone after    : {cl1}")
    if stats.get("cache"):
        c = stats["cache"]
        print(f"cache          : {c['digest_hits']:,} digest hit(s), "
              f"{c['digest_misses']:,} computed, "
              f"{c['gib_not_reread']:.1f} GiB not re-read, "
              f"{c['buckets_skipped_resume']} bucket(s) skipped by cache")
    print(f"buckets skipped: {stats.get('buckets_skipped_resume',0)} already "
          f"journaled, {stats.get('buckets_skipped_cache',0)} cache-complete")

    if args.manifest:
        Path(args.manifest).parent.mkdir(parents=True, exist_ok=True)
        Path(args.manifest).write_text(json.dumps({
            "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "mode": mode, "strategy": args.mode, "root": str(root),
            "pool": args.pool, "target_gib": args.target_gib,
            "stats": stats, "tally": dict(tally),
            "reclaimed_logical_bytes": reclaimed,
            "capacity_before": cap0, "capacity_after": cap1,
            "clone_before": cl0, "clone_after": cl1,
            "skipped_files": scan.skipped[:2000],
            "skipped_files_total": len(scan.skipped),
        }, indent=2) + "\n", encoding="utf-8", errors="surrogateescape")
        print(f"manifest: {args.manifest}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
