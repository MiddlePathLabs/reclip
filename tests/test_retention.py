"""Bounded pools and retention: the two things that keep disk and CPU sane."""

import dataclasses
import sys
import threading
import time
from pathlib import Path

import pytest

from reclip import netguard  # noqa: F401 - imported so conftest stubs it
from reclip.queues import BoundedExecutor, QueueFull
from reclip.retention import RetentionSweeper
from reclip.service import JobService

FAKE = Path(__file__).resolve().parent / "fixtures" / "fake_ytdlp.py"


@pytest.fixture
def engine(settings, store, monkeypatch):
    from reclip import service as service_module
    from reclip import ytdlp as ytdlp_module

    monkeypatch.setattr(ytdlp_module, "executable",
                        lambda _settings: [sys.executable, str(FAKE)])
    monkeypatch.setattr(service_module.ytdlp, "executable",
                        lambda _settings: [sys.executable, str(FAKE)])
    return JobService(settings, store)


def _wait(service, job_id, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = service.status(job_id)
        if status["state"] in {"completed", "failed", "cancelled"}:
            return status
        time.sleep(0.02)
    raise AssertionError("job did not settle")


def _download(engine, url="https://example.com/v"):
    job = engine.create({"url": url, "format": "mp4"})
    return _wait(engine, job["job_id"])


# -- queues ---------------------------------------------------------------


def test_executor_runs_tasks():
    pool = BoundedExecutor("test", workers=2, capacity=4)
    seen = []
    done = threading.Event()

    def task():
        seen.append(1)
        if len(seen) == 3:
            done.set()

    for _ in range(3):
        pool.submit(task)
    assert done.wait(5)
    pool.shutdown()


def test_executor_rejects_when_full():
    pool = BoundedExecutor("test", workers=1, capacity=1)
    blocker = threading.Event()
    pool.submit(blocker.wait)
    with pytest.raises(QueueFull):
        pool.submit(lambda: None)
    blocker.set()
    pool.shutdown()


def test_executor_run_returns_the_value():
    pool = BoundedExecutor("test", workers=1, capacity=4)
    assert pool.run(lambda: 42, timeout=5) == 42
    pool.shutdown()


def test_executor_run_times_out():
    pool = BoundedExecutor("test", workers=1, capacity=4)
    stop = threading.Event()
    with pytest.raises(TimeoutError):
        pool.run(lambda: stop.wait(5), timeout=0.2)
    stop.set()
    pool.shutdown()


def test_executor_propagates_task_errors():
    pool = BoundedExecutor("test", workers=1, capacity=4)

    def boom():
        raise ValueError("nope")

    with pytest.raises(ValueError):
        pool.run(boom, timeout=5)
    pool.shutdown()


def test_executor_failing_task_does_not_kill_the_worker():
    pool = BoundedExecutor("test", workers=1, capacity=4)
    with pytest.raises(ValueError):
        pool.run(lambda: (_ for _ in ()).throw(ValueError("x")), timeout=5)
    assert pool.run(lambda: "alive", timeout=5) == "alive"
    pool.shutdown()


def test_shutdown_refuses_new_work():
    pool = BoundedExecutor("test", workers=1, capacity=2)
    pool.shutdown()
    with pytest.raises(QueueFull):
        pool.submit(lambda: None)


# -- download queue in the service ---------------------------------------


def test_downloads_are_bounded_and_reject_when_saturated(engine, monkeypatch):
    """A full queue must fail fast with a clear error, not hang a request."""
    engine._downloads = BoundedExecutor("download", workers=1, capacity=1)
    monkeypatch.setenv("FAKE_YTDLP_MODE", "stall")

    first = engine.create({"url": "https://example.com/a", "format": "mp4"})
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if engine.status(first["job_id"])["state"] == "downloading":
            break
        time.sleep(0.02)

    from reclip.errors import Unavailable

    engine.create({"url": "https://example.com/b", "format": "mp4"})  # fills the slot
    with pytest.raises(Unavailable):
        engine.create({"url": "https://example.com/c", "format": "mp4"})

    engine.cancel(first["job_id"])
    engine.shutdown(timeout=10)


# -- retention ------------------------------------------------------------


def test_retention_expires_old_completed_media_but_keeps_the_row(engine, settings, store):
    status = _download(engine)
    job_id = status["job_id"]
    stored = settings.download_dir / store.get(job_id)["final_relpath"]
    assert stored.exists()

    store.update(job_id, finished_at=time.time() - 10 * 3600)
    sweeper = RetentionSweeper(dataclasses.replace(settings, retention_hours=1), store)
    result = sweeper.sweep()

    assert result["expired"] == 1
    assert not stored.exists()
    job = store.get(job_id)
    assert job["state"] == "completed"          # history still lists it
    assert job["final_relpath"] is None
    assert job["title"] == "Fake Video"
    assert engine.history()[0]["available"] is False


def test_retention_leaves_recent_media_alone(engine, settings, store):
    status = _download(engine)
    sweeper = RetentionSweeper(dataclasses.replace(settings, retention_hours=24), store)
    assert sweeper.sweep()["expired"] == 0
    assert (settings.download_dir / store.get(status["job_id"])["final_relpath"]).exists()


def test_retention_never_deletes_a_resumable_partial(engine, settings, store, monkeypatch):
    """A failed job's partial file is what resume needs; it must survive."""
    monkeypatch.setenv("FAKE_YTDLP_MODE", "partial")
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    status = _wait(engine, job["job_id"])
    assert status["state"] == "failed"

    incoming = settings.download_dir / ".incoming" / job["job_id"]
    assert incoming.exists()

    store.update(job["job_id"], finished_at=time.time() - 100 * 3600)
    sweeper = RetentionSweeper(
        dataclasses.replace(settings, retention_hours=1, max_storage_bytes=1), store
    )
    sweeper.sweep()

    assert incoming.exists(), "a resumable partial file was swept"
    assert store.get(job["job_id"])["state"] == "failed"


def test_quota_expires_the_oldest_media_first(engine, settings, store):
    first = _download(engine, "https://example.com/1")
    second = _download(engine, "https://example.com/2")
    first_path = settings.download_dir / store.get(first["job_id"])["final_relpath"]
    second_path = settings.download_dir / store.get(second["job_id"])["final_relpath"]
    store.update(first["job_id"], finished_at=time.time() - 100)
    store.update(second["job_id"], finished_at=time.time() - 50)

    # Room for one file only.
    quota = dataclasses.replace(settings, max_storage_bytes=2048)
    sweeper = RetentionSweeper(quota, store)
    result = sweeper.sweep()

    assert result["quota_exceeded"] is True
    assert not first_path.exists()
    assert second_path.exists()


def test_quota_is_not_applied_when_unset(engine, settings, store):
    _download(engine)
    sweeper = RetentionSweeper(dataclasses.replace(settings, max_storage_bytes=None), store)
    assert sweeper.sweep()["expired"] == 0


def test_orphan_directories_are_reported_not_deleted_by_default(engine, settings, store):
    """An .incoming dir with no row may hold a resume's partial file: keep it."""
    stray = settings.download_dir / ".incoming" / ("0" * 32)
    stray.mkdir(parents=True)
    (stray / "media.mp4.part").write_bytes(b"x")

    sweeper = RetentionSweeper(settings, store)
    result = sweeper.sweep()
    assert result["orphans"] == 0
    assert stray.exists()
    assert f".incoming/{'0' * 32}" in result["untracked"]


def test_orphan_directory_of_a_deleted_job_is_removed_only_when_opted_in(engine, settings, store):
    job_id = "0" * 32
    store.create(
        job_id, source_url="https://example.com/v", title="t", uploader=None,
        duration=None, format_choice="mp4", requested_format_id=None,
        playlist_index=None, plan={"format_selector": "137"},
    )
    store.set_state(job_id, "failed")
    assert store.begin_delete(job_id)
    store.finish_delete(job_id)
    stray = settings.download_dir / ".incoming" / job_id
    stray.mkdir(parents=True)
    (stray / "media.mp4.part").write_bytes(b"x")

    # Even with the flag on, a directory with no row is never removed.
    unknown = settings.download_dir / ".incoming" / ("f" * 32)
    unknown.mkdir(parents=True)
    opt_in = dataclasses.replace(settings, delete_untracked=True)
    result = RetentionSweeper(opt_in, store).sweep()
    assert result["orphans"] == 1
    assert not stray.exists()
    assert unknown.exists()


def test_working_directories_of_live_jobs_are_kept(engine, settings, store, monkeypatch):
    monkeypatch.setenv("FAKE_YTDLP_MODE", "partial")
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    _wait(engine, job["job_id"])
    incoming = settings.download_dir / ".incoming" / job["job_id"]

    sweeper = RetentionSweeper(settings, store)
    assert sweeper.sweep()["orphans"] == 0
    assert incoming.exists()


def test_storage_usage_reports_completed_and_partial(engine, settings, store, monkeypatch):
    _download(engine)
    monkeypatch.setenv("FAKE_YTDLP_MODE", "partial")
    job = engine.create({"url": "https://example.com/v2", "format": "mp4"})
    _wait(engine, job["job_id"])

    usage = RetentionSweeper(settings, store).storage_usage()
    assert usage["completed_bytes"] > 0
    assert usage["partial_bytes"] > 0
    assert usage["quota_bytes"] is None


def test_sweeper_thread_runs_and_stops(settings, store):
    sweeper = RetentionSweeper(
        dataclasses.replace(settings, sweep_interval=10.0), store
    )
    sweeper.start()
    assert sweeper._thread is not None and sweeper._thread.is_alive()
    sweeper.stop()
    assert sweeper._thread is None


def test_storage_endpoint_reports_usage(client, settings):
    payload = client.get("/api/storage").get_json()
    assert set(payload) == {"completed_bytes", "partial_bytes", "quota_bytes"}


def test_healthz_reports_jobs_and_storage(client):
    payload = client.get("/healthz").get_json()
    assert payload["status"] == "ok"
    assert "storage" in payload
    assert payload["active_jobs"] == 0
