"""Guards that exactly one ReClip process owns a data directory.

Jobs are driven by threads inside one process, so two processes sharing a
volume would both resume the same job and race on its files. The lock is an
advisory whole-file lock, which the OS releases when the holder dies — so a
container that was killed leaves no lock behind, while a genuinely live
sibling is still detected.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
    import msvcrt


class RuntimeLockError(RuntimeError):
    """Another live process owns this data directory."""


def runtime_epoch():
    """A value that changes whenever the machine or container restarts."""
    boot_id = Path("/proc/sys/kernel/random/boot_id")
    try:
        value = boot_id.read_text(encoding="ascii").strip()
        if value:
            return value
    except OSError:
        pass
    try:
        stat = Path("/proc/1/stat").read_text(encoding="utf-8", errors="replace")
        fields = stat.rsplit(")", 1)[-1].split()
        if len(fields) > 19:
            return f"pid1-{fields[19]}"
    except OSError:
        pass
    return f"host-{socket.gethostname()}"


def _try_lock(handle):
    if fcntl is not None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


def _unlock(handle):
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        else:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


class RuntimeGuard:
    """Hold an exclusive lock for the lifetime of the process."""

    def __init__(self, lock_path):
        self.lock_path = Path(lock_path)
        self._handle = None

    def acquire(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.lock_path, "a+", encoding="utf-8")
        if not _try_lock(handle):
            handle.close()
            raise RuntimeLockError(
                f"Another ReClip process is already using {self.lock_path.parent}"
            )
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        os.fsync(handle.fileno())
        self._handle = handle
        return runtime_epoch()

    def close(self):
        if self._handle is None:
            return
        _unlock(self._handle)
        self._handle.close()
        self._handle = None
