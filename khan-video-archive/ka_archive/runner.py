"""Long-running, resumable archive worker.

One instance only.  Progress lives in the state database, so the worker can be
killed at any moment and restarted without losing or redoing verified work.

Exit codes
----------
  0  queue exhausted — every runnable video processed
  3  halted because a storage reserve would be violated (not an error)
  4  interrupted by a signal
  5  another instance already holds the lock
  6  halted because of an external restriction (all remaining are unavailable)
  7  the required network path (SOCKS5 proxy) is down — nothing was attempted

Logging is size-rotated so unattended operation cannot fill the disk with logs.
"""
from __future__ import annotations

import fcntl
import logging
import logging.handlers
import os
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import (capacity, config, download, export, priority, queue, reports,
               state, upgrade)

LOG_DIR = config.METADATA / "logs"
LOG_FILE = LOG_DIR / "khan-video-archive.log"
LOCK_FILE = config.METADATA / "khan-video-archive.lock"

EXIT_OK = 0
EXIT_STORAGE = 3
EXIT_INTERRUPTED = 4
EXIT_LOCKED = 5
EXIT_RESTRICTED = 6
EXIT_NETWORK = 7

_log = logging.getLogger("ka_archive.worker")
_stop = {"flag": False, "signal": None}


def _handle_signal(signum, _frame):
    _stop["flag"] = True
    _stop["signal"] = signum
    _log.warning("signal %s received: finishing the current item then stopping",
                 signum)


def setup_logging(foreground: bool = True, level: int = logging.INFO) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _log.setLevel(level)
    _log.handlers.clear()
    # Log in UTC so entries line up with the UTC timestamps in the state DB.
    fmt = logging.Formatter(
        "%(asctime)sZ %(levelname)-7s %(message)s", "%Y-%m-%dT%H:%M:%S")
    fmt.converter = time.gmtime

    fh = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    _log.addHandler(fh)

    if foreground:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        _log.addHandler(sh)


class AlreadyRunning(RuntimeError):
    pass


class WorkerLock:
    """Exclusive, non-blocking process lock.  Never starts a second worker."""

    def __init__(self, path: Path = LOCK_FILE):
        self.path = Path(path)
        self._fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("w")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._fh.close()
            self._fh = None
            raise AlreadyRunning(
                f"another archive worker holds {self.path}")
        self._fh.write(f"{os.getpid()}\n")
        self._fh.flush()
        return self

    def __exit__(self, *exc):
        if self._fh:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
        return False


@dataclass
class RunResult:
    exit_code: int
    reason: str
    processed: int = 0
    downloaded: int = 0
    exported: int = 0
    replaced: int = 0
    failed: int = 0
    unavailable: int = 0
    bytes_downloaded: int = 0
    started_utc: str = ""
    finished_utc: str = ""
    per_group: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _capacity_report(reason: str) -> Path:
    """Refresh the snapshot and write the halt reason to its own file."""
    capacity.write_report()
    return capacity.write_halt_report(reason)


def run(priorities: list[int] | None = None, limit: int | None = None,
        do_export: bool = True, foreground: bool = True,
        pace: float = 1.0, max_hours: float | None = None,
        archive_reserve_gib: float | None = None,
        kalite_reserve_gib: float | None = None) -> RunResult:
    started = state.now()
    result = RunResult(exit_code=EXIT_OK, reason="queue exhausted",
                       started_utc=started)
    if foreground:
        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

    try:
        with WorkerLock():
            return _run_locked(result, priorities, limit, do_export, pace,
                               max_hours, archive_reserve_gib,
                               kalite_reserve_gib)
    except AlreadyRunning as exc:
        _log.error("%s", exc)
        return RunResult(exit_code=EXIT_LOCKED, reason=str(exc),
                         started_utc=started, finished_utc=state.now())


def _run_locked(result: RunResult, priorities, limit, do_export, pace,
                max_hours, archive_reserve_gib, kalite_reserve_gib):
    conn = state.connect()
    t0 = time.time()

    ok, detail = download.proxy_reachable()
    if not ok:
        _log.error("network preflight failed: %s", detail)
        _log.error("no downloads attempted; queue untouched. Start the proxy "
                   "and rerun, or set KA_YTDLP_PROXY to a working endpoint.")
        result.exit_code = EXIT_NETWORK
        result.reason = f"network preflight failed: {detail}"
        result.finished_utc = state.now()
        return result
    _log.info("network preflight: %s", detail)

    rows = queue.runnable(conn, priorities=priorities, limit=limit)
    _log.info("queue: %d runnable entr%s (priorities=%s)",
              len(rows), "y" if len(rows) == 1 else "ies",
              priorities or "all")

    scans = {"pending": 0, "total": 0}

    a = capacity.archive_stats(archive_reserve_gib)
    k = capacity.kalite_stats(kalite_reserve_gib)
    _log.info("capacity: archive %.1f GiB free / %.1f GiB reserve; "
              "kalite %.1f GiB free / %.1f GiB reserve",
              a.free_gib, a.reserve_gib, k.free_gib, k.reserve_gib)

    for n, row in enumerate(rows, 1):
        if _stop["flag"]:
            result.exit_code = EXIT_INTERRUPTED
            result.reason = f"interrupted by signal {_stop['signal']}"
            _log.warning("stopping: %s", result.reason)
            break
        if max_hours and (time.time() - t0) > max_hours * 3600:
            result.exit_code = EXIT_INTERRUPTED
            result.reason = f"time budget of {max_hours}h reached"
            _log.warning("stopping: %s", result.reason)
            break

        a = capacity.archive_stats(archive_reserve_gib)
        k = capacity.kalite_stats(kalite_reserve_gib)
        ok, why = capacity.can_start_next(row["estimate_bytes"], a, k)
        if not ok:
            result.exit_code = EXIT_STORAGE
            result.reason = f"storage reserve would be violated: {why}"
            _log.warning("halting: %s", result.reason)
            _log.warning("capacity report: %s", _capacity_report(result.reason))
            break

        _attempt(conn, row, n, len(rows), result, do_export, scans)
        if pace:
            time.sleep(pace)

    else:
        # Loop finished without break: nothing left that can run.
        if not rows:
            remaining = queue.deferred(conn)
            result.exit_code = EXIT_RESTRICTED if remaining else EXIT_OK
            result.reason = (
                f"no runnable entries; {len(remaining)} deferred "
                f"(unavailable)" if remaining else "queue exhausted")

    if result.exit_code in (EXIT_OK, EXIT_RESTRICTED) and not _stop["flag"]:
        _retry_pass(conn, result, do_export, scans, archive_reserve_gib,
                    kalite_reserve_gib, pace)

    if do_export and scans["pending"]:
        scans["total"] += _scan()
        scans["pending"] = 0
    if scans["total"]:
        _log.info("KA Lite content scans run: %d", scans["total"])

    result.finished_utc = state.now()
    _log.info("done: exit=%d reason=%s processed=%d downloaded=%d exported=%d "
              "replaced=%d failed=%d unavailable=%d bytes=%d",
              result.exit_code, result.reason, result.processed,
              result.downloaded, result.exported, result.replaced,
              result.failed, result.unavailable, result.bytes_downloaded)
    _finalise(conn)
    return result


SCAN_EVERY = 10
MAX_ATTEMPTS = 3


def _attempt(conn, row, n, total, result, do_export, scans) -> str:
    """Process one queue entry.  Returns the acquisition status."""
    ytid = row["youtube_id"]
    _log.info("[%d/%d] P%d %s %s %s", n, total, row["priority"],
              row["subject_group"], f"{row['global_index']:05d}", ytid)

    out = download.download_one(conn, _download_row(conn, ytid))
    result.processed += 1
    if out.status in ("VERIFIED", "PREVIOUSLY_EXISTING"):
        result.downloaded += 1
        if out.path and out.path.is_file():
            result.bytes_downloaded += out.path.stat().st_size
        if do_export:
            published = _export_and_publish(conn, ytid, result)
            result.exported += published
            if published:
                scans["pending"] += published
                # KA Lite only re-annotates on container start, so a periodic
                # `videoscan` is what makes new files playable.
                if scans["pending"] >= SCAN_EVERY:
                    scans["total"] += _scan()
                    scans["pending"] = 0
    elif out.status == "UNAVAILABLE":
        result.unavailable += 1
    else:
        result.failed += 1
        _log.warning("  failed: %s", out.detail)

    group = row["subject_group"]
    result.per_group[group] = result.per_group.get(group, 0) + 1
    return out.status


def _retry_pass(conn, result, do_export, scans, archive_reserve_gib,
                kalite_reserve_gib, pace) -> None:
    """Retry transient failures without waiting for a restart.

    Only entries still below MAX_ATTEMPTS are retried, so a permanently broken
    video cannot loop forever.
    """
    rows = conn.execute(
        "SELECT q.*, d.status, d.attempts FROM queue q "
        "JOIN downloads d ON d.youtube_id = q.youtube_id "
        "WHERE d.status = 'FAILED' AND d.attempts < ? "
        "ORDER BY q.priority, q.global_index", (MAX_ATTEMPTS,)
    ).fetchall()
    if not rows:
        return
    _log.info("retry pass: %d failed entr%s below the attempt limit",
              len(rows), "y" if len(rows) == 1 else "ies")
    for n, row in enumerate(rows, 1):
        if _stop["flag"]:
            return
        a = capacity.archive_stats(archive_reserve_gib)
        k = capacity.kalite_stats(kalite_reserve_gib)
        ok, why = capacity.can_start_next(row["estimate_bytes"], a, k)
        if not ok:
            _log.warning("retry pass halted: %s", why)
            return
        status = _attempt(conn, row, n, len(rows), result, do_export, scans)
        if status in ("VERIFIED", "PREVIOUSLY_EXISTING"):
            # It failed on an earlier pass and has now succeeded.
            result.failed = max(0, result.failed - 1)
        if pace:
            time.sleep(pace)


def _scan() -> int:
    """Ask KA Lite to re-derive availability from the content directory."""
    if not config.KALITE_CONTAINER:
        _log.info("KA Lite videoscan skipped (KA_KALITE_CONTAINER unset)")
        return 0
    try:
        out = export.scan_kalite()
        ok = "Annotation complete" in out or "complete" in out.lower()
        _log.info("KA Lite videoscan: %s", "ok" if ok else out.strip()[:120])
        return 1
    except Exception as exc:  # noqa: BLE001 - a failed scan must not stop downloads
        _log.warning("KA Lite videoscan failed: %s", exc)
        return 0


def _download_row(conn, youtube_id: str):
    return conn.execute("SELECT * FROM downloads WHERE youtube_id=?",
                        (youtube_id,)).fetchone()


def _export_and_publish(conn, youtube_id: str, result: RunResult) -> int:
    """Export one video and place it in KA Lite using the safe swap path."""
    row = _download_row(conn, youtube_id)
    target = config.KALITE_CONTENT / f"{youtube_id}.mp4"

    src_info = download.probe_media(Path(row["out_path"])) if row["out_path"] else None
    if src_info is None:
        _log.warning("  export skipped: canonical media unreadable")
        return 0

    existing_info = download.probe_media(target) if target.is_file() else None
    verdict = upgrade.evaluate(src_info, existing_info)

    if verdict.decision == "retain":
        state.ensure_export_row(conn, youtube_id, row["global_index"])
        state.update_export(conn, youtube_id, status="REUSED",
                            src_path=row["out_path"], export_path=str(target),
                            method="existing",
                            vcodec=existing_info.get("vcodec"),
                            acodec=existing_info.get("acodec"),
                            pix_fmt=existing_info.get("pix_fmt"),
                            width=existing_info.get("width"),
                            height=existing_info.get("height"),
                            duration=existing_info.get("duration"),
                            size_bytes=existing_info.get("size_bytes"),
                            verified=1, error_reason=None)
        _log.info("  export: retained existing (%s)", verdict.reason)
        return 0

    out = export.export_one(conn, row)
    if out.status != "EXPORTED":
        _log.warning("  export failed: %s", out.detail)
        return 0

    swap = upgrade.upgrade_from_staged(conn, youtube_id, row["global_index"])
    if swap.get("result") == "replaced":
        result.replaced += 1
        _log.info("  export: %s (%s)", verdict.decision, verdict.reason)
        return 1
    _log.warning("  export placement failed: %s", swap.get("reason"))
    return 0


def _finalise(conn) -> None:
    """Refresh the derived artefacts so the archive is always self-describing."""
    try:
        reports.download_status(conn)
        reports.export_status(conn)
        queue.write_csv(conn, config.METADATA / "download-queue.csv")
    except Exception as exc:  # noqa: BLE001 - reporting must never break the run
        _log.error("report refresh failed: %s", exc)


def status() -> dict:
    """Read-only view of the worker and queue for operators."""
    lock_held = False
    if LOCK_FILE.exists():
        try:
            with LOCK_FILE.open("r") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            lock_held = True
    conn = state.connect()
    counts = {r["status"]: r["c"] for r in conn.execute(
        "SELECT status, COUNT(*) c FROM downloads GROUP BY status")}
    by_group = {r["subject_group"]: r["c"] for r in conn.execute(
        "SELECT subject_group, COUNT(*) c FROM queue GROUP BY subject_group")}
    return {
        "worker_running": lock_held,
        "lock_file": str(LOCK_FILE),
        "log_file": str(LOG_FILE),
        "queue_total": conn.execute("SELECT COUNT(*) c FROM queue").fetchone()["c"],
        "queue_by_subject": by_group,
        "download_status": counts,
        "export_pending": queue.export_pending(conn),
        "runnable": len(queue.runnable(conn)),
        "capacity": capacity.report(),
    }
