"""Regressions for defects found in independent review.

Each test here corresponds to a bug that shipped in an earlier commit of this
branch, so the test fails against that code and passes now.
"""

import dataclasses
import sys
import time
from pathlib import Path

import pytest

from reclip.errors import Conflict, InvalidRequest
from reclip.retention import RetentionSweeper
from reclip.service import JobService

FAKE = Path(__file__).resolve().parent / "fixtures" / "fake_ytdlp.py"

PLAN = {
    "source_url": "https://example.com/v",
    "extractor": "Fake",
    "video_id": "fake0001",
    "export_format": "mp4",
    "kind": "video",
    "extension": ".mp4",
    "requested_format_id": None,
    "playlist_index": None,
    "streams": [{"id": "137", "ext": "mp4", "protocol": "https",
                 "vcodec": "avc1", "acodec": "none"}],
    "format_selector": "137",
}


@pytest.fixture
def engine(settings, store, monkeypatch):
    from reclip import service as service_module
    from reclip import ytdlp as ytdlp_module

    monkeypatch.setattr(ytdlp_module, "executable",
                        lambda _settings: [sys.executable, str(FAKE)])
    monkeypatch.setattr(service_module.ytdlp, "executable",
                        lambda _settings: [sys.executable, str(FAKE)])
    return JobService(settings, store)


def _wait(service, job_id, timeout=40.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = service.status(job_id)
        if status["state"] in {"completed", "failed", "cancelled"}:
            return status
        time.sleep(0.02)
    raise AssertionError("job did not settle")


def _insert(store, job_id, *, state="preparing", plan=None, url="https://example.com/v"):
    store.create(
        job_id, source_url=url, title="t", uploader=None, duration=None,
        format_choice="mp4", requested_format_id=None, playlist_index=None,
        plan=plan or PLAN,
    )
    if state != "preparing":
        store.set_state(job_id, state)
    return job_id


# -- the phase deadlines must actually advance ----------------------------


def test_a_long_healthy_download_is_not_killed_by_the_prepare_budget(
    engine, settings, monkeypatch
):
    """Progress has to move the tracker past "preparing".

    Before the fix `Deadlines.observe()` was never called, so every download
    outliving PREPARE_TIMEOUT was stopped with a misleading
    "Timed out while preparing the download".
    """
    monkeypatch.setenv("FAKE_YTDLP_MODE", "slow")
    monkeypatch.setenv("FAKE_YTDLP_STEPS", "10")
    monkeypatch.setenv("FAKE_YTDLP_STEP_DELAY", "0.6")
    # Interpreter start-up alone costs ~0.6 s, so a 1 s prepare budget raced it
    # and turned this into a flaky test.
    engine.settings = dataclasses.replace(
        settings, prepare_timeout=3.0, idle_timeout=30.0, attempt_timeout=120.0
    )

    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    status = _wait(engine, job["job_id"], timeout=60)

    assert status["state"] == "completed", status.get("error")
    assert status["error_code"] is None


def test_a_stalled_transfer_is_judged_by_the_idle_budget(engine, settings, monkeypatch):
    """A silent child must trip idle_timeout, not prepare_timeout."""
    monkeypatch.setenv("FAKE_YTDLP_MODE", "stall")
    engine.settings = dataclasses.replace(
        settings, prepare_timeout=30.0, idle_timeout=1.0, attempt_timeout=60.0
    )
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    status = _wait(engine, job["job_id"], timeout=60)

    assert status["state"] == "failed"
    assert status["error_code"] == "idle_timeout"


# -- cancel must not strand a job ----------------------------------------


def test_cancelling_a_finished_job_leaves_it_completed(engine, store):
    """The lost side of a cancel/finish race must not overwrite the winner."""
    job_id = "1" * 32
    _insert(store, job_id)
    store.finish(job_id, "completed", final_relpath="x.mp4")

    with pytest.raises(Conflict):
        engine.cancel(job_id)

    job = store.get(job_id)
    assert job["state"] == "completed", "cancel overwrote a finished job"
    assert job["final_relpath"] == "x.mp4"


def test_a_cancelled_job_cannot_be_settled_as_completed(engine, store):
    job_id = "2" * 32
    _insert(store, job_id, state="downloading")
    assert store.transition(job_id, ("preparing", "downloading", "processing"),
                            "cancelling") is True

    # The worker's own transitions must refuse now.
    assert store.transition(job_id, ("preparing",), "downloading") is False
    assert store.finish(job_id, "completed", only_from=("processing",),
                        final_relpath="x.mp4") is False
    assert store.get(job_id)["state"] == "cancelling"


def test_cancel_is_idempotent_only_while_active(engine, store):
    job_id = "3" * 32
    _insert(store, job_id, state="downloading")
    engine.cancel(job_id)
    assert store.get(job_id)["state"] == "cancelled"
    with pytest.raises(Conflict):
        engine.cancel(job_id)


# -- crash recovery -------------------------------------------------------


def test_an_interrupted_deletion_is_finished_at_startup(engine, store, settings):
    job_id = "4" * 32
    _insert(store, job_id)
    stored = settings.download_dir / f"{job_id}.mp4"
    stored.write_bytes(b"x")
    store.finish(job_id, "completed", final_relpath=f"{job_id}.mp4")
    assert store.begin_delete(job_id) is True
    # Simulate a crash here: the row is left in "deleting".
    assert store.get(job_id)["state"] == "deleting"

    engine.recover()

    assert store.get(job_id)["state"] == "deleted"
    assert not stored.exists()


def test_shutdown_settles_jobs_that_no_worker_will_run(engine, store):
    """Queued work must not be left in an active state with nobody to run it."""
    job_id = "5" * 32
    _insert(store, job_id, state="preparing")
    engine.shutdown(timeout=2)
    assert store.get(job_id)["state"] == "interrupted"
    assert store.get(job_id)["error_code"] == "interrupted"


def test_shutdown_settles_a_cancelling_job_as_cancelled(engine, store):
    job_id = "6" * 32
    _insert(store, job_id, state="cancelling")
    engine.shutdown(timeout=2)
    assert store.get(job_id)["state"] == "cancelled"


# -- retention must see every completed job -------------------------------


def test_retention_expires_beyond_the_first_page(store, settings):
    """>200 completed jobs must all be visible to the TTL pass.

    Retention used to page the completed list, so once 200 newer jobs existed
    the TTL and the quota silently stopped applying.
    """
    total = 205
    for index in range(total):
        job_id = f"{index:032x}"
        _insert(store, job_id)
        name = f"{job_id}.mp4"
        (settings.download_dir / name).write_bytes(b"x")
        store.finish(job_id, "completed", final_relpath=name, size_bytes=1)
        store.update(job_id, finished_at=time.time() - 10 * 3600)

    sweeper = RetentionSweeper(dataclasses.replace(settings, retention_hours=1), store)
    result = sweeper.sweep()

    assert result["expired"] == total
    assert store.completed_with_media() == []


def test_retention_skips_a_job_that_changed_state_after_the_snapshot(engine, store,
                                                                     settings):
    """A row re-read between snapshot and delete must not be swept."""
    job_id = "7" * 32
    _insert(store, job_id)
    name = f"{job_id}.mp4"
    (settings.download_dir / name).write_bytes(b"x")
    store.finish(job_id, "completed", final_relpath=name, size_bytes=1)
    stale = store.get(job_id)

    # The job is resumed while the sweeper holds its snapshot.
    store.set_state(job_id, "downloading")
    local = settings.download_dir / ".incoming" / job_id
    local.mkdir(parents=True)
    (local / "media.mp4.part").write_bytes(b"y" * 100)

    sweeper = RetentionSweeper(dataclasses.replace(settings, retention_hours=1), store)
    assert sweeper._expire(stale) == 0
    assert (local / "media.mp4.part").exists()
    assert (settings.download_dir / name).exists()


def test_unreferenced_media_is_reported_never_deleted(engine, store, settings):
    """Untracked files in the download root survive the sweep, old or young.

    The old implementation deleted any 32-hex-named file past a grace period
    even with retention and quotas disabled — unacceptable on a NAS library
    where the database may be gone entirely.
    """
    referenced = "8" * 32
    _insert(store, referenced)
    (settings.download_dir / f"{referenced}.mp4").write_bytes(b"x")
    store.finish(referenced, "completed", final_relpath=f"{referenced}.mp4")

    stray = settings.download_dir / f"{'9' * 32}.mp4"
    stray.write_bytes(b"z")
    old = time.time() - 1000
    import os

    os.utime(stray, (old, old))

    young = settings.download_dir / f"{'a' * 32}.mp4"
    young.write_bytes(b"z")

    sweeper = RetentionSweeper(settings, store)
    result = sweeper.sweep()
    assert result["stray_files"] == 0
    assert stray.exists(), "an old untracked file was deleted"
    assert young.exists(), "a just-renamed file must not be swept"
    assert (settings.download_dir / f"{referenced}.mp4").exists()
    assert stray.name in result["untracked"]
    assert young.name in result["untracked"]


# -- the SSRF guard covers resume too ------------------------------------


def test_resume_applies_the_ssrf_guard(engine, store, real_netguard):
    job_id = "b" * 32
    # The shared settings fixture allows private hosts; the guard has to run here.
    engine.settings = dataclasses.replace(engine.settings, allow_private_hosts=False)
    _insert(store, job_id, state="failed", url="http://169.254.169.254/x")
    store.finish(job_id, "failed", error_code="x", error_message="boom")

    with pytest.raises(InvalidRequest):
        engine.resume(job_id)


def test_create_applies_the_ssrf_guard(engine, real_netguard):
    engine.settings = dataclasses.replace(engine.settings, allow_private_hosts=False)
    with pytest.raises(InvalidRequest):
        engine.create({"url": "http://127.0.0.1/x", "format": "mp4"})


# -- contract -------------------------------------------------------------


def test_a_client_supplied_title_still_names_the_file(engine, monkeypatch):
    job = engine.create({"url": "https://example.com/v", "format": "mp4",
                         "title": "From the client"})
    status = _wait(engine, job["job_id"])
    assert status["state"] == "completed"
    assert status["filename"] == "From the client.mp4"


def test_download_returns_200_like_the_original_api(client, fake_engine):
    response = client.post("/api/download", json={"url": "https://example.com/v"})
    assert response.status_code == 200


@pytest.fixture
def fake_engine(monkeypatch, sample_info):
    from reclip import service as service_module
    from reclip.ytdlp import DownloadOutcome, ProbeResult

    monkeypatch.setattr(service_module.ytdlp, "fetch_info",
                        lambda s, u: ProbeResult(info=sample_info, entries=[sample_info]))

    def run_download(settings, plan, task_dir, *, on_event, cancel_event=None,
                     playlist_item=None):
        target = task_dir / "media.mp4"
        target.write_bytes(b"\x00" * 8)
        on_event({"kind": "final", "path": str(target)})
        return DownloadOutcome(0, str(target), None)

    monkeypatch.setattr(service_module.ytdlp, "run_download", run_download)
