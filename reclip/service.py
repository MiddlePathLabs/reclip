"""Job orchestration: the only thing that turns a request into a download.

One job owns one directory under ``downloads/.incoming/<job_id>`` so that a
partial file, its ``.part`` siblings and its post-processing temporaries are
all isolated to that job. A finished file is moved out of that directory into
``downloads/`` in one atomic rename, which is what makes "resumable" and
"finished" distinguishable on disk.

Cancelling and failing never delete the incoming directory: that is exactly
what a later resume needs.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import filenames, netguard, plan as plan_module, ytdlp
from .errors import Conflict, InvalidRequest, NotFound, ReclipError, Unavailable
from .queues import BoundedExecutor, QueueFull
from .process import ProcessCancelled
from .store import ACTIVE_STATES, DELETABLE_STATES, RESUMABLE_STATES, JobStore

log = logging.getLogger(__name__)

INCOMING_DIRNAME = ".incoming"
PROGRESS_MIN_INTERVAL = 0.75
# States a job may hold while a download attempt owns a child process.
PROCESSING_STATES = ("processing",)
# States a cancelling job may be in when its worker gives up.
CANCELLING_STATES = ("cancelling",)

PUBLIC_FIELDS = (
    "title", "uploader", "duration", "format_choice", "size_bytes",
    "created_at", "finished_at", "playlist_index",
)


def new_job_id():
    return uuid.uuid4().hex


def task_dirname(job_id):
    return f"{INCOMING_DIRNAME}/{job_id}"


def _guard(url, settings):
    """Refuse a target inside the network before any engine touches it.

    Applied here rather than only in the HTTP routes so that resume, restart and
    the CLI cannot bypass it.
    """
    return netguard.check_target(url, allow_private=settings.allow_private_hosts)


def _stored_file(download_dir, relative):
    """Resolve a stored relative path, or ``None`` when it escapes or is gone.

    Every file a job reports is re-derived from the download directory here, so
    a database row can never be used to read a path outside it.
    """
    if not isinstance(relative, str) or not relative:
        return None
    root = Path(download_dir).resolve()
    try:
        candidate = (root / relative).resolve()
    except OSError:
        return None
    if candidate == root or root not in candidate.parents:
        return None
    return candidate if candidate.is_file() else None


class JobService:
    """Coordinates the store, the engine and a bounded pool of workers."""

    def __init__(self, settings, store: JobStore, download_pool=None, metadata_pool=None):
        self.settings = settings
        self.store = store
        self._lock = threading.RLock()
        self._active: set[str] = set()
        self._cancel: dict[str, threading.Event] = {}
        self._downloads = download_pool or BoundedExecutor(
            "download",
            workers=settings.max_downloads,
            capacity=settings.max_downloads * 8,
        )
        self._metadata = metadata_pool or BoundedExecutor(
            "metadata",
            workers=settings.max_probes,
            capacity=settings.max_probes * 8,
        )

    # -- lifecycle --------------------------------------------------------
    def recover(self):
        """Settle whatever the previous process left half-done."""
        recovered = self.store.recover()
        if recovered:
            log.info("marked %d job(s) interrupted after restart", len(recovered))
        finished = self._finish_pending_deletes()
        if finished:
            log.info("finished %d interrupted deletion(s)", finished)
        return recovered

    def _finish_pending_deletes(self):
        """Complete deletions that a crash interrupted before the row settled."""
        count = 0
        for job in self.store.deleting_jobs():
            try:
                self._remove_job_files(job)
            finally:
                self.store.finish_delete(job["job_id"])
            count += 1
        return count

    def shutdown(self, timeout=15.0):
        """Stop accepting work, stop the children, and settle the job rows.

        Queued work never starts, so it has to be recorded as cancelled here;
        otherwise a row would sit in ``preparing`` (or ``cancelling``) with
        nothing left to move it until the next startup.
        """
        with self._lock:
            events = list(self._cancel.values())
        for event in events:
            event.set()
        self._downloads.shutdown(timeout=timeout)
        self._metadata.shutdown(timeout=min(timeout, 5.0))

        for job in self.store.active_jobs():
            state = job["state"]
            target = "cancelled" if state == "cancelling" else "interrupted"
            message = "Cancelled" if target == "cancelled" else "Interrupted by shutdown"
            self.store.finish(
                job["job_id"], target, only_from=(state,),
                error_code=target, error_message=message,
            )

    # -- metadata ---------------------------------------------------------
    def probe(self, url):
        """Fetch metadata through the bounded pool."""
        return self._bounded_metadata(
            lambda: ytdlp.fetch_info(self.settings, _guard(url, self.settings))
        )

    def expand(self, url):
        """Expand a playlist through the bounded pool."""
        return self._bounded_metadata(
            lambda: ytdlp.fetch_playlist(self.settings, _guard(url, self.settings))
        )

    def _bounded_metadata(self, task):
        try:
            return self._metadata.run(task, timeout=self.settings.probe_timeout * 2)
        except QueueFull:
            raise Unavailable(
                "The server is busy; try again in a moment", code="busy"
            ) from None
        except TimeoutError:
            raise Unavailable("Timed out waiting for metadata", code="busy") from None

    # -- paths ------------------------------------------------------------
    def incoming_dir(self, job_id):
        return self.settings.download_dir / INCOMING_DIRNAME / job_id

    def incoming_root(self):
        return self.settings.download_dir / INCOMING_DIRNAME

    def file_path(self, job_id):
        """Return the absolute path of a finished job's media file."""
        job = self.store.get(job_id)
        if job is None:
            raise NotFound("Job not found")
        if job.get("state") != "completed":
            raise NotFound("File not ready")
        path = _stored_file(self.settings.download_dir, job.get("final_relpath"))
        if path is None:
            raise NotFound("File is no longer available")
        return path

    # -- queries ----------------------------------------------------------
    def status(self, job_id):
        job = self.store.get(job_id)
        if job is None:
            raise NotFound("Job not found")
        return public_job(job)

    def list(self, limit=50, cursor=None):
        jobs, next_cursor = self.store.list(limit=limit, cursor=cursor)
        return [public_job(job) for job in jobs], next_cursor

    def history(self, limit=None):
        """Finished downloads, newest first — read from the job database.

        There is no separate history file: a completed job row already carries
        everything the list needs, and ``available`` is computed from disk at
        read time so a removed file is reported honestly.
        """
        bounded = limit or self.settings.history_limit
        jobs, _cursor = self.store.list(limit=bounded, states=("completed",))
        items = []
        for job in jobs:
            entry = public_job(job)
            entry["available"] = _stored_file(self.settings.download_dir,
                                              job.get("final_relpath")) is not None
            items.append(entry)
        return items

    def thumbnail_path(self, job_id):
        job = self.store.get(job_id)
        if job is None:
            raise NotFound("Job not found")
        relative = job.get("thumbnail_relpath")
        path = _stored_file(self.settings.download_dir, relative)
        if path is None:
            raise NotFound("No thumbnail for this job")
        return path

    # -- creation ---------------------------------------------------------
    def create(self, payload, *, title_override=None):
        """Validate a request, pin its plan and start the download."""
        url = ytdlp.validate_url(payload.get("url"))
        export_format = _export_format(payload)
        requested = payload.get("format_id") or None
        if requested is not None:
            try:
                requested = plan_module.validate_format_id(requested)
            except plan_module.PlanError as exc:
                raise InvalidRequest(str(exc)) from None
        playlist_item = _playlist_item(payload)

        info = self.probe(url)
        entry = _select_entry(info, playlist_item)
        try:
            resolved = plan_module.resolve_plan(
                url, export_format, requested, info=entry, playlist_index=playlist_item
            )
        except plan_module.PlanError as exc:
            raise InvalidRequest(str(exc)) from None

        # An explicit name wins, then a client-supplied title (which the original
        # API accepted), then the title the site reports.
        title = (
            _text(title_override)
            or _text(payload.get("title"))
            or _text(entry.get("title"))
        )
        job_id = new_job_id()
        job = self.store.create(
            job_id,
            source_url=url,
            title=title[:500],
            uploader=_text(entry.get("uploader"))[:200],
            duration=_duration(entry.get("duration")),
            format_choice=resolved["export_format"],
            requested_format_id=requested,
            playlist_index=playlist_item,
            plan=resolved,
        )

        self._start(job_id)
        return public_job(job)

    def resume(self, job_id):
        """Continue a stopped job, reusing whatever is already on disk."""
        job = self.store.get(job_id)
        if job is None:
            raise NotFound("Job not found")
        if job["state"] not in RESUMABLE_STATES:
            raise Conflict(f"Job is {job['state']} and cannot be resumed")
        current = self._validated_plan(job)
        self.store.update(job_id, plan_json=current)
        self._start(job_id)
        return self.status(job_id)

    def _validated_plan(self, job):
        """Re-resolve the stored plan and confirm the source has not changed."""
        stored = job.get("plan_json")
        if not stored:
            raise Conflict("Job has no stored plan; start a new download")
        info = self.probe(job["source_url"])
        entry = _select_entry(info, job.get("playlist_index"))
        try:
            current = plan_module.resolve_plan(
                job["source_url"],
                job["format_choice"],
                job.get("requested_format_id"),
                info=entry,
                playlist_index=job.get("playlist_index"),
            )
            plan_module.validate_resume(stored, current)
        except plan_module.PlanError as exc:
            raise Conflict(str(exc)) from None
        return current

    def restart(self, job_id):
        """Discard partial media and download the same plan again."""
        job = self.store.get(job_id)
        if job is None:
            raise NotFound("Job not found")
        if job["state"] not in RESUMABLE_STATES:
            raise Conflict(f"Job is {job['state']} and cannot be restarted")
        # Validate the plan *before* discarding anything: if the source changed,
        # resume() refuses, and destroying the partial first would have thrown
        # away the only copy for no reason.
        plan = self._validated_plan(job)
        self._clear_incoming(job_id)
        self.store.update(job_id, plan_json=plan)
        self._start(job_id)
        return self.status(job_id)

    def cancel(self, job_id):
        job = self.store.get(job_id)
        if job is None:
            raise NotFound("Job not found")

        # Claim the cancel atomically. A plain read-then-write loses to a worker
        # that finishes in the same window, which would leave the row in
        # "cancelling" with nothing left to settle it.
        if not self.store.transition(job_id, ACTIVE_STATES, "cancelling"):
            current = self.store.get(job_id)
            state = current["state"] if current else "unknown"
            raise Conflict(f"Job is {state} and cannot be cancelled")

        with self._lock:
            event = self._cancel.get(job_id)
        if event is None:
            # No live worker owns it (another process had it); settle directly.
            self.store.finish(job_id, "cancelled", only_from=("cancelling",),
                              error_code="cancelled", error_message="Cancelled")
        else:
            event.set()
        return self.status(job_id)

    def delete(self, job_id):
        job = self.store.get(job_id)
        if job is None:
            raise NotFound("Job not found")
        if job["state"] not in DELETABLE_STATES:
            raise Conflict(f"Job is {job['state']} and cannot be deleted")
        if not self.store.begin_delete(job_id):
            raise Conflict("Job state changed while deleting")
        try:
            self._remove_job_files(job)
        finally:
            self.store.finish_delete(job_id)

        return {"job_id": job_id, "state": "deleted"}

    # -- worker -----------------------------------------------------------
    def _start(self, job_id):
        with self._lock:
            if job_id in self._active:
                raise Conflict("Job is already running")
            # Move out of the previous terminal state before the worker runs so
            # that callers never observe a stale status after resume/restart.
            self.store.set_state(job_id, "preparing")
            event = threading.Event()
            self._cancel[job_id] = event
            self._active.add(job_id)

        def task():
            self._work(job_id, event)

        try:
            self._downloads.submit(task)
        except QueueFull:
            with self._lock:
                self._active.discard(job_id)
                self._cancel.pop(job_id, None)
            self.store.finish(
                job_id, "failed",
                error_code="queue_full",
                error_message="Too many downloads in progress; try again shortly",
            )
            raise Unavailable(
                "Too many downloads in progress; try again shortly", code="busy"
            ) from None

    def _work(self, job_id, cancel_event):
        try:
            self._run(job_id, cancel_event)
        except BaseException:  # never let a worker die silently
            log.exception("unhandled failure while running job %s", job_id)
            try:
                self.store.finish(
                    job_id, "failed",
                    error_code="internal_error",
                    error_message="Internal download error",
                )
            except Exception:  # pragma: no cover - database is gone
                log.exception("could not record failure for job %s", job_id)
        finally:
            with self._lock:
                self._active.discard(job_id)
                self._cancel.pop(job_id, None)

    def _run(self, job_id, cancel_event):
        job = self.store.get(job_id)
        if job is None:
            return
        resolved = job.get("plan_json")
        if not resolved:
            self.store.finish(job_id, "failed", error_code="invalid_plan",
                              error_message="Download plan is missing")
            return

        attempt_no = self.store.begin_attempt(job_id)
        if attempt_no is None:
            return

        progress_writer = _ProgressWriter(self.store, job_id)
        task_dir = self.incoming_dir(job_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        playlist_item = job.get("playlist_index")

        try:
            # Claim the transition rather than asserting it: a cancel that
            # arrived while the child was starting must win, not be overwritten.
            if not self.store.transition(job_id, ("preparing",), "downloading"):
                self.store.finish_attempt(job_id, attempt_no, "cancelled")
                return
            outcome = ytdlp.run_download(
                self.settings,
                resolved,
                task_dir,
                on_event=progress_writer.handle,
                cancel_event=cancel_event,
                playlist_item=playlist_item,
            )
        except ProcessCancelled:
            self.store.finish_attempt(job_id, attempt_no, "cancelled")
            self.store.finish(job_id, "cancelled", only_from=CANCELLING_STATES,
                              error_code="cancelled", error_message="Cancelled")
            return
        except ReclipError as exc:
            self.store.finish_attempt(job_id, attempt_no, "failed")
            self.store.finish(job_id, "failed", only_from=ACTIVE_STATES,
                              error_code=exc.code, error_message=_clip(exc.message))
            return
        except Exception:
            log.exception("download attempt failed for job %s", job_id)
            self.store.finish_attempt(job_id, attempt_no, "failed")
            self.store.finish(job_id, "failed", only_from=ACTIVE_STATES,
                              error_code="internal_error",
                              error_message="Internal download error")
            return

        if outcome.exit_code != 0:
            self.store.finish_attempt(job_id, attempt_no, "failed", outcome.exit_code)
            self.store.finish(
                job_id, "failed", only_from=ACTIVE_STATES,
                error_code="download_failed",
                error_message=_clip(outcome.error_message or "Download failed"),
            )
            return

        if not self.store.transition(job_id, ("downloading",), "processing"):
            # Cancelled between the last output line and here.
            self.store.finish_attempt(job_id, attempt_no, "cancelled", outcome.exit_code)
            return
        try:
            final = self._finalize(job_id, task_dir, outcome.reported_path, resolved)
        except ReclipError as exc:
            self.store.finish_attempt(job_id, attempt_no, "failed", outcome.exit_code)
            self.store.finish(job_id, "failed", only_from=PROCESSING_STATES,
                              error_code=exc.code, error_message=_clip(exc.message))
            return

        self.store.finish_attempt(job_id, attempt_no, "completed", outcome.exit_code)
        self.store.finish(
            job_id, "completed", only_from=PROCESSING_STATES,
            final_relpath=final["relative_path"],
            filename=final["filename"],
            size_bytes=final["size_bytes"],
            thumbnail_relpath=final.get("thumbnail_relpath"),
            error_code=None,
            error_message=None,
        )

    # -- finalising -------------------------------------------------------
    def _finalize(self, job_id, task_dir, reported_path, resolved):
        """Move the produced media into place and describe it."""
        job = self.store.get(job_id)
        expected = resolved.get("extension") or ".mp4"
        source = _resolve_output(task_dir, reported_path, expected)
        root = self.settings.download_dir.resolve()
        ext = source.suffix.lower()
        target_name, target = self._physical_target(root, job, job_id, ext)

        try:
            # The atomic rename is what makes "finished" trustworthy, so insist
            # on it rather than letting shutil.move silently fall back to a
            # copy when the two paths are on different filesystems.
            if os.stat(source).st_dev != os.stat(root).st_dev:
                raise ReclipError(
                    "The download directory and its temporary files must be on the "
                    "same filesystem",
                    code="storage_error",
                )
            os.replace(source, target)
        except ReclipError:
            raise
        except OSError as exc:
            raise ReclipError(f"Could not store the download: {exc.strerror}",
                              code="storage_error") from None

        thumbnail_relpath = _store_thumbnail(task_dir, root, job_id)
        shutil.rmtree(task_dir, ignore_errors=True)

        size = target.stat().st_size
        if size <= 0:
            target.unlink(missing_ok=True)
            raise ReclipError("Downloaded file is empty", code="empty_file")

        try:
            filename = filenames.build_filename(
                job.get("title"), job_id, ext,
                max_chars=self.settings.filename_max_chars,
                max_bytes=self.settings.filename_max_bytes,
            )
        except filenames.InvalidFilename:
            filename = f"{job_id}{ext}"

        return {
            "relative_path": target_name,
            "filename": filename,
            "size_bytes": size,
            "thumbnail_relpath": thumbnail_relpath,
        }

    def _physical_target(self, root, job, job_id, ext):
        """Pick the physical ``Title [job_id].ext`` name in the download root.

        The job id makes the name unique per job, but a file with that exact
        name can still pre-exist (a crashed finalization, or a user's own file
        on a NAS). An existing file is only ever replaced when the job row
        itself references it; anything else is left untouched and a
        `` (n)`` disambiguator is used instead, so finalization can never
        overwrite an unrelated file.
        """
        referenced = job.get("final_relpath")
        for disambiguator in range(0, 1000):
            try:
                name = filenames.build_physical_filename(
                    job.get("title"), job_id, ext,
                    max_chars=self.settings.filename_max_chars,
                    max_bytes=self.settings.filename_max_bytes,
                    disambiguator=disambiguator,
                )
            except filenames.InvalidFilename:
                # Only reachable with an unsupported extension or a byte
                # budget too small for the suffix; keep the legacy name.
                if disambiguator == 0:
                    name = f"{job_id}{ext}"
                else:
                    break
            candidate = root / name
            if not candidate.exists() or name == referenced:
                return name, candidate
        raise ReclipError(
            "Could not find a free filename for the download", code="storage_error"
        )

    # -- cleanup ----------------------------------------------------------
    def _clear_incoming(self, job_id):
        shutil.rmtree(self.incoming_dir(job_id), ignore_errors=True)

    def _remove_job_files(self, job):
        self._clear_incoming(job["job_id"])
        for field in ("final_relpath", "thumbnail_relpath"):
            path = _stored_file(self.settings.download_dir, job.get(field))
            if path is not None:
                try:
                    path.unlink()
                except OSError:
                    log.warning("could not remove %s for job %s", path, job["job_id"])


class _ProgressWriter:
    """Persists progress snapshots, throttled to one write per interval."""

    def __init__(self, store, job_id, interval=PROGRESS_MIN_INTERVAL):
        self.store = store
        self.job_id = job_id
        self.interval = interval
        self._last_write = 0.0
        self._last_value = None

    def handle(self, event):
        from . import progress as progress_module

        now = time.time()
        kind = event.get("kind")
        if kind == "download":
            value = progress_module.normalize_download(event.get("data"), now)
        elif kind == "postprocess":
            value = progress_module.normalize_postprocess(event.get("data"), now)
        else:
            return

        terminal = value.get("status") in {"finished", "error"}
        if not terminal and now - self._last_write < self.interval:
            return
        if value == self._last_value:
            return
        self._last_write = now
        self._last_value = value
        try:
            self.store.update(self.job_id, progress_json=value)
        except Exception:  # progress is best effort; never fail a download for it
            log.debug("could not persist progress for %s", self.job_id)


def _resolve_output(task_dir, reported_path, expected_extension):
    """Find the media file a download produced, inside the task directory."""
    root = Path(task_dir).resolve()
    temporary = {".part", ".ytdl", ".tmp", ".temp"}

    if reported_path:
        candidate = Path(reported_path)
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate = candidate.resolve(strict=False)
        if root not in candidate.parents:
            raise ReclipError("Downloaded file is outside the task directory",
                              code="invalid_output")
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate

    candidates = [
        path for path in root.rglob("*")
        if path.is_file()
        and path.suffix.lower() == expected_extension
        and path.suffix.lower() not in temporary
    ]
    if not candidates:
        raise ReclipError("Download finished but no media file was produced",
                          code="missing_output")
    return max(candidates, key=lambda path: path.stat().st_size)


def _store_thumbnail(task_dir, root, job_id):
    """Move a downloaded thumbnail alongside the media, if there is one."""
    try:
        candidates = [
            path for path in Path(task_dir).rglob("*")
            if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
        ]
    except OSError:
        return None
    if not candidates:
        return None
    source = max(candidates, key=lambda path: path.stat().st_size)
    name = f"{job_id}-thumb{source.suffix.lower()}"
    try:
        shutil.move(str(source), str(root / name))
    except OSError:
        return None
    return name


def _select_entry(info, playlist_item):
    if playlist_item is None:
        return info.info
    index = playlist_item - 1
    if 0 <= index < len(info.entries):
        return info.entries[index]
    return info.info


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _duration(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value >= 0 else None


def _clip(message, limit=500):
    text = " ".join(str(message or "").split())
    return text[:limit]


MAX_PLAYLIST_ITEM = 1000


def _export_format(payload):
    try:
        return plan_module.normalize_format(payload.get("format"))
    except plan_module.PlanError as exc:
        raise InvalidRequest(str(exc)) from None


def _playlist_item(payload):
    raw = payload.get("playlist_index")
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise InvalidRequest("Invalid playlist index")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise InvalidRequest("Invalid playlist index") from None
    if value < 1 or value > MAX_PLAYLIST_ITEM:
        raise InvalidRequest("Invalid playlist index")
    return value


def public_job(job):
    """The job shape the API and the CLI expose."""
    state = job["state"]
    item = {
        "job_id": job["job_id"],
        "status": _status_of(state),
        "state": state,
        "error": job.get("error_message"),
        "error_code": job.get("error_code"),
        "filename": job.get("filename"),
        "progress": job.get("progress_json"),
        "can_resume": state in RESUMABLE_STATES,
        "can_cancel": state in {"preparing", "downloading", "processing"},
    }
    for name in PUBLIC_FIELDS:
        item[name] = job.get(name)
    if state == "completed" and job.get("final_relpath"):
        item["download_url"] = f"/api/file/{job['job_id']}"
        if job.get("thumbnail_relpath"):
            item["thumbnail_url"] = f"/api/thumb/{job['job_id']}"
    return item


def _status_of(state):
    """Map the internal state onto the original three-value status contract."""
    if state in {"preparing", "downloading", "processing", "cancelling"}:
        return "downloading"
    if state == "completed":
        return "done"
    if state == "deleted":
        return "deleted"
    return "error"
