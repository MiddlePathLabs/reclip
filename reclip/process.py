"""Bounded, cancellable execution of child processes.

The download engine never uses ``subprocess.run``: yt-dlp and ffmpeg must be
stoppable mid-flight, their output must be readable while they run, and a
silent child must not be able to hang a worker past its deadline. This module
is the only place in ReClip that starts a process.
"""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field


class ProcessCancelled(Exception):
    """Raised only once a requested stop has been confirmed."""

    def __init__(self, exit_code=None):
        super().__init__("Process cancelled")
        self.exit_code = exit_code


class ProcessStopError(RuntimeError):
    """The child could not be confirmed dead; the caller must not clean up."""


class ProcessTimeout(subprocess.TimeoutExpired):
    """A deadline expired; ``reason`` says which one."""

    def __init__(self, cmd, timeout, reason):
        super().__init__(cmd, timeout)
        self.reason = reason


@dataclass
class Deadlines:
    """Phase-aware deadlines for one attempt.

    A single wall-clock limit is either too short for a long video or too long
    to catch a wedged extractor, so each phase gets its own budget and the
    whole attempt gets a hard ceiling on top.
    """

    prepare: float = 120.0
    idle: float = 300.0
    process: float = 1800.0
    attempt: float = 14400.0
    clock: object = field(default=time.monotonic)

    def __post_init__(self):
        now = self.clock()
        self.started_at = now
        self.phase = "preparing"
        self.phase_started_at = now
        self.last_progress_at = now
        self._last_marker = None

    def start_phase(self, phase):
        if self.phase != phase:
            now = self.clock()
            self.phase = phase
            self.phase_started_at = now
            self.last_progress_at = now

    def observe(self, event):
        """Advance phase tracking from a structured progress event."""
        if not isinstance(event, dict):
            return
        kind = event.get("kind")
        data = event.get("data") or {}
        if kind == "download":
            status = data.get("status")
            if status == "downloading":
                self.start_phase("downloading")
                marker = (data.get("downloaded_bytes"), data.get("fragment_index"))
                if marker != self._last_marker and any(v is not None for v in marker):
                    self._last_marker = marker
                    self.last_progress_at = self.clock()
            elif status == "finished":
                self.start_phase("processing")
                self._last_marker = None
        elif kind == "postprocess":
            self.start_phase("processing")

    def expired_reason(self):
        now = self.clock()
        if now - self.started_at >= self.attempt:
            return "attempt_timeout"
        if self.phase == "preparing" and now - self.phase_started_at >= self.prepare:
            return "prepare_timeout"
        if self.phase == "downloading" and now - self.last_progress_at >= self.idle:
            return "idle_timeout"
        if self.phase == "processing" and now - self.phase_started_at >= self.process:
            return "process_timeout"
        return None


def _windows_kill_tree(pid, timeout):
    try:
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _signal_tree(process, group_id, sig, timeout=3):
    """Signal the whole process group so ffmpeg dies with yt-dlp."""
    if os.name == "nt":
        return _windows_kill_tree(process.pid, timeout)
    try:
        os.killpg(group_id, sig)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return True


def _stop(process, reader, group_id):
    """Stop the child and its output reader; return whether both are gone."""
    _signal_tree(process, group_id, signal.SIGTERM)
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    reader.join(timeout=2)

    if process.poll() is None or reader.is_alive():
        _signal_tree(process, group_id, getattr(signal, "SIGKILL", signal.SIGTERM))
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        reader.join(timeout=2)

    # A child that exited between the poll and the signal makes taskkill report
    # failure even though there is nothing left to stop, so judge by state.
    return process.poll() is not None and not reader.is_alive()


def run_streaming(cmd, on_line, *, deadlines=None, cancel_event=None, label="process"):
    """Run *cmd*, forwarding each output line to *on_line* before it exits.

    Returns the exit code. Raises :class:`ProcessCancelled` after a confirmed
    stop, :class:`ProcessTimeout` when a deadline expires, and
    :class:`ProcessStopError` when the child or its reader will not die.
    """
    popen_kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "shell": False,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled()

    if deadlines is None:
        deadlines = Deadlines()

    try:
        process = subprocess.Popen(cmd, **popen_kwargs)
    except FileNotFoundError:
        raise ProcessStopError(f"{label} executable not found") from None

    if os.name == "nt":
        group_id = None
    else:
        try:
            group_id = os.getpgid(process.pid)
        except ProcessLookupError:
            group_id = process.pid

    callback_errors = queue.Queue(maxsize=1)

    def consume():
        try:
            assert process.stdout is not None
            for line in process.stdout:
                on_line(line.rstrip("\r\n"))
        except BaseException as exc:  # a callback or pipe failure is fatal
            try:
                callback_errors.put_nowait(exc)
            except queue.Full:
                pass
        finally:
            if process.stdout is not None:
                process.stdout.close()

    reader = threading.Thread(target=consume, name=f"reclip-{label}-output", daemon=True)
    reader.start()

    def require_stopped():
        if not _stop(process, reader, group_id):
            raise ProcessStopError(f"Unable to confirm {label} stopped")

    try:
        while process.poll() is None:
            try:
                error = callback_errors.get_nowait()
            except queue.Empty:
                error = None
            else:
                require_stopped()
                raise error

            if cancel_event is not None and cancel_event.is_set():
                require_stopped()
                raise ProcessCancelled(process.returncode)

            reason = deadlines.expired_reason()
            if reason is not None:
                elapsed = max(0.0, time.monotonic() - deadlines.started_at)
                require_stopped()
                raise ProcessTimeout(cmd, elapsed, reason)

            time.sleep(0.05)

        # The child has exited, so its pipe is closed and the reader only has to
        # drain what is already buffered. Allow generous time for a large
        # backlog so a slow callback is not mistaken for a stuck process.
        reader.join(timeout=30)
        if reader.is_alive():
            require_stopped()

        try:
            error = callback_errors.get_nowait()
        except queue.Empty:
            pass
        else:
            raise error
        return process.returncode
    except BaseException:
        if process.poll() is None or reader.is_alive():
            require_stopped()
        raise
