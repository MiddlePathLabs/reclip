"""Storage quotas and retention.

The rule this module exists to enforce: only a *completed* job's media is ever
removed automatically. A job that failed, was cancelled, or was interrupted by
a restart keeps its partial file, because that file is exactly what a resume
needs; sweeping it would turn "resume" into "start over" without telling
anyone. The job row survives too, so the history still lists what was removed.
"""

from __future__ import annotations

import logging
import shutil
import threading
import time


log = logging.getLogger(__name__)

COMPLETED = "completed"


class RetentionSweeper:
    def __init__(self, settings, store, *, clock=time.time):
        self.settings = settings
        self.store = store
        self.clock = clock
        self._stop = threading.Event()
        self._thread = None

    # -- public -----------------------------------------------------------
    def sweep(self):
        """Apply the TTL and then the quota; return what was done."""
        result = {"expired": 0, "bytes_freed": 0, "quota_exceeded": False}
        now = self.clock()

        completed = [job for job in self._completed_jobs() if job.get("final_relpath")]

        if self.settings.retention_hours:
            cutoff = now - self.settings.retention_hours * 3600
            for job in completed:
                finished = job.get("finished_at") or job.get("created_at") or 0
                if finished < cutoff:
                    freed = self._expire(job)
                    if freed:
                        result["expired"] += 1
                        result["bytes_freed"] += freed

        if self.settings.max_storage_bytes:
            remaining = [
                job for job in self._completed_jobs() if job.get("final_relpath")
            ]
            total = sum(self._size_of(job) for job in remaining)
            # Oldest first, so the quota behaves like an LRU of finished media.
            for job in sorted(remaining, key=lambda item: item.get("finished_at") or 0):
                if total <= self.settings.max_storage_bytes:
                    break
                freed = self._expire(job)
                if freed:
                    total -= freed
                    result["expired"] += 1
                    result["bytes_freed"] += freed
                    result["quota_exceeded"] = True

        result["orphans"] = self._clean_orphans()
        return result

    def storage_usage(self):
        """Bytes currently used by completed media and by resumable partials."""
        completed = sum(
            self._size_of(job) for job in self._completed_jobs() if job.get("final_relpath")
        )
        partial = 0
        incoming = self.settings.download_dir / ".incoming"
        if incoming.is_dir():
            for path in incoming.rglob("*"):
                if path.is_file():
                    try:
                        partial += path.stat().st_size
                    except OSError:
                        continue
        return {
            "completed_bytes": completed,
            "partial_bytes": partial,
            "quota_bytes": self.settings.max_storage_bytes,
        }

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._loop, name="reclip-retention", daemon=True
        )
        self._thread.start()

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    # -- internals --------------------------------------------------------
    def _loop(self):
        while not self._stop.wait(self.settings.sweep_interval):
            try:
                result = self.sweep()
            except Exception:  # a sweeper must never take the app down
                log.exception("retention sweep failed")
                continue
            if result["expired"] or result["orphans"]:
                log.info(
                    "retention: expired %d job(s), freed %d bytes, removed %d orphan dir(s)",
                    result["expired"], result["bytes_freed"], result["orphans"],
                )

    def _completed_jobs(self):
        jobs, _cursor = self.store.list(limit=200, states=(COMPLETED,))
        return jobs

    def _size_of(self, job):
        path = self._path_of(job.get("final_relpath"))
        if path is None:
            return 0
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def _path_of(self, relative):
        if not isinstance(relative, str) or not relative:
            return None
        root = self.settings.download_dir.resolve()
        try:
            candidate = (root / relative).resolve()
        except OSError:
            return None
        if candidate == root or root not in candidate.parents:
            return None
        return candidate if candidate.is_file() else None

    def _expire(self, job):
        """Delete a completed job's media but keep its row for the history."""
        freed = 0
        for field in ("final_relpath", "thumbnail_relpath"):
            path = self._path_of(job.get(field))
            if path is None:
                continue
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                log.warning("could not remove %s", path)
                continue
            freed += size if field == "final_relpath" else 0
        self.store.expire(job["job_id"])
        shutil.rmtree(self.settings.download_dir / ".incoming" / job["job_id"],
                      ignore_errors=True)
        return freed

    def _clean_orphans(self):
        """Remove working directories that no live job owns."""
        incoming = self.settings.download_dir / ".incoming"
        if not incoming.is_dir():
            return 0
        removed = 0
        for entry in incoming.iterdir():
            if not entry.is_dir():
                continue
            job = self.store.get(entry.name)
            # A directory with no row, or one whose job was deleted, is litter.
            if job is not None and job["state"] != "deleted":
                continue
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
        return removed

    def reset_partials(self, job_ids):
        """Delete partial media for the given jobs (used by an explicit restart)."""
        for job_id in job_ids:
            shutil.rmtree(self.settings.download_dir / ".incoming" / job_id,
                          ignore_errors=True)
