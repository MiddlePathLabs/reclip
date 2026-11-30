"""Storage quotas and retention.

The rule this module exists to enforce: only a *completed* job's media is ever
removed automatically, and only while retention/quota settings ask for it —
both are disabled by default because the download directory is often a permanent
NAS library. A job that failed, was cancelled, or was interrupted by a restart
keeps its partial file, because that file is exactly what a resume needs.

Files in the download root that no job row references are *reported*, never
deleted: a filename pattern alone never proves ownership, and a lost or wiped
database must not turn into wiped media. Destructive cleanup of untracked files
only runs when ``RECLIP_DELETE_UNTRACKED=1`` is set explicitly *and* the
database still holds the job row in ``deleted`` state, which is the only
ownership evidence accepted. The job row survives quota/TTL expiry too, so the
history still lists what was removed.
"""

from __future__ import annotations

import logging
import shutil
import threading
import time

from . import filenames


log = logging.getLogger(__name__)

COMPLETED = "completed"
# Grace period before an unreferenced file may be removed even when the
# operator explicitly enabled destructive cleanup.
STRAY_GRACE_SECONDS = 300.0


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

        if self.settings.retention_hours:
            cutoff = now - self.settings.retention_hours * 3600
            for job in self._completed_jobs():
                finished = job.get("finished_at") or job.get("created_at") or 0
                if finished < cutoff:
                    freed = self._expire(job)
                    if freed:
                        result["expired"] += 1
                        result["bytes_freed"] += freed

        if self.settings.max_storage_bytes:
            # Oldest first, so the quota behaves like an LRU of finished media,
            # and over the *whole* set rather than a page of it.
            remaining = self._completed_jobs()
            total = sum(self._size_of(job) for job in remaining)
            for job in remaining:
                if total <= self.settings.max_storage_bytes:
                    break
                freed = self._expire(job)
                if freed:
                    total -= freed
                    result["expired"] += 1
                    result["bytes_freed"] += freed
                    result["quota_exceeded"] = True

        orphans_removed, orphans_untracked = self._clean_orphans()
        strays_removed, strays_untracked = self._clean_stray_files()
        result["orphans"] = orphans_removed
        result["stray_files"] = strays_removed
        result["untracked"] = sorted(orphans_untracked + strays_untracked)
        if result["untracked"]:
            log.info(
                "retention: %d untracked file(s)/dir(s) in %s reported but kept: %s",
                len(result["untracked"]), self.settings.download_dir,
                ", ".join(result["untracked"]),
            )
        return result

    def storage_usage(self):
        """Bytes currently used by completed media and by resumable partials."""
        completed = sum(self._size_of(job) for job in self._completed_jobs())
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
        return self.store.completed_with_media()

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
        """Delete a completed job's media, keeping its row for the history.

        The row is re-read first: a snapshot taken at the start of the sweep can
        be stale, and deleting the working directory of a job that has since
        been resumed would destroy exactly the partial file a resume needs.
        """
        current = self.store.get(job["job_id"])
        if current is None or current["state"] != COMPLETED:
            return 0
        if current.get("final_relpath") != job.get("final_relpath"):
            return 0

        freed = 0
        for field in ("final_relpath", "thumbnail_relpath"):
            path = self._path_of(current.get(field))
            if path is None:
                continue
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                log.warning("could not remove %s", path)
                continue
            if field == "final_relpath":
                freed += size
        self.store.expire(current["job_id"])
        return freed

    def _clean_orphans(self):
        """Account for working directories in ``.incoming`` that no live job owns.

        Returns ``(removed, untracked)``. Nothing is removed unless
        ``delete_untracked`` is enabled *and* the database proves the directory
        belonged to a deleted job; a directory with no row (for example after
        database loss) is only reported, because it may hold the partial file
        a resume needs.
        """
        incoming = self.settings.download_dir / ".incoming"
        if not incoming.is_dir():
            return 0, []
        removed = 0
        untracked = []
        for entry in sorted(incoming.iterdir()):
            if not entry.is_dir():
                continue
            job = self.store.get(entry.name)
            if job is not None and job["state"] != "deleted":
                continue  # a live job's working directory
            if (job is not None and self.settings.delete_untracked):
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
            else:
                # No row, or cleanup not explicitly enabled: report, never delete.
                untracked.append(f".incoming/{entry.name}")
        return removed, untracked

    def _clean_stray_files(self):
        """Account for files in the download root that no job row references.

        Returns ``(removed, untracked)``. A crash between the finalising rename
        and the database write leaves a complete file here, and a NAS holds
        plenty of files ReClip never wrote — so by default nothing is deleted
        and every untracked file is reported instead. Deletion requires the
        explicit ``delete_untracked`` flag *and* a database row in ``deleted``
        state whose id the filename carries: the name alone never proves
        ownership, and with the database gone no file is ever touched.
        """
        root = self.settings.download_dir
        if not root.is_dir():
            return 0, []
        now = self.clock()
        removed = 0
        untracked = []
        for path in sorted(root.iterdir()):
            if not path.is_file():
                continue
            job_id = filenames.job_id_of_stored_name(path.name)
            if job_id is None:
                untracked.append(path.name)
                continue
            job = self.store.get(job_id)
            if job is not None and path.name in {
                job.get("final_relpath"), job.get("thumbnail_relpath"),
            }:
                continue  # referenced by a live row
            if job is not None and job["state"] != "deleted":
                # A live job's own file (e.g. an interrupted finalization whose
                # row write was lost): keep it and report it.
                untracked.append(path.name)
                continue
            if job is not None and self.settings.delete_untracked:
                try:
                    if now - path.stat().st_mtime < STRAY_GRACE_SECONDS:
                        untracked.append(path.name)
                        continue
                except OSError:
                    untracked.append(path.name)
                    continue
                try:
                    path.unlink()
                    removed += 1
                    continue
                except OSError:
                    log.warning("could not remove stray file %s", path)
            # No row (database loss) or cleanup not enabled: report only.
            untracked.append(path.name)
        return removed, untracked
