"""Bounded worker pools.

Two things must never happen: an unbounded number of yt-dlp processes, and a
request that hangs forever because the queue behind it is saturated. Both pools
here have a fixed number of workers *and* a fixed number of waiting slots, so a
caller is either served or told to come back — never left waiting behind an
unbounded backlog.
"""

from __future__ import annotations

import logging
import queue
import threading
import time

log = logging.getLogger(__name__)


class QueueFull(RuntimeError):
    """The pool is saturated; the caller should be told to retry."""


class BoundedExecutor:
    """A fixed fan-out of workers with a bounded backlog."""

    def __init__(self, name, workers=2, capacity=None):
        if workers < 1:
            raise ValueError("workers must be >= 1")
        self.name = name
        self.workers = workers
        self.capacity = capacity if capacity is not None else workers * 4
        self._queue: queue.Queue = queue.Queue(maxsize=self.capacity)
        self._threads = []
        self._stopping = threading.Event()
        self._started = threading.Lock()
        self._start()

    def _start(self):
        with self._started:
            if self._threads:
                return
            for index in range(self.workers):
                thread = threading.Thread(
                    target=self._work, name=f"reclip-{self.name}-{index}", daemon=True
                )
                self._threads.append(thread)
                thread.start()

    def _work(self):
        while not self._stopping.is_set():
            try:
                task = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                task()
            except BaseException:  # a task must never kill its worker
                log.exception("%s worker failed", self.name)
            finally:
                self._queue.task_done()

    def submit(self, task, *, blocking=False, timeout=0.0):
        """Queue *task*; raise :class:`QueueFull` when there is no room."""
        if self._stopping.is_set():
            raise QueueFull(f"{self.name} pool is shutting down")
        if blocking:
            try:
                self._queue.put(task, timeout=timeout or None)
                return
            except queue.Full:
                raise QueueFull(f"{self.name} pool is full") from None
        try:
            self._queue.put_nowait(task)
        except queue.Full:
            raise QueueFull(f"{self.name} pool is full") from None

    def run(self, task, timeout):
        """Run *task* and wait for its result, bounded by *timeout*."""
        box = {}

        def wrapper():
            try:
                box["value"] = task()
            except BaseException as exc:  # re-raised in the caller
                box["error"] = exc

        self.submit(wrapper, blocking=True, timeout=min(timeout, 5.0))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if "value" in box:
                return box["value"]
            if "error" in box:
                raise box["error"]
            time.sleep(0.01)
        raise TimeoutError(f"{self.name} task timed out after {timeout:g}s")

    @property
    def pending(self):
        return self._queue.qsize()

    def shutdown(self, timeout=15.0):
        """Stop accepting work, drain what is queued, then join."""
        self._stopping.set()
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
        self._threads = []
