"""End-to-end engine tests against a real child process.

A fake yt-dlp stands in for the network and the media; everything else — the
command builder, process spawning, line streaming, progress parsing, the job
database and the finalising move — runs for real.
"""

import json
import sys
import time
from pathlib import Path

import pytest

from reclip import ytdlp
from reclip.service import JobService
from reclip.store import JobStore

FAKE = Path(__file__).resolve().parent / "fixtures" / "fake_ytdlp.py"


@pytest.fixture
def engine(settings, store, monkeypatch):
    """Service wired to the fake downloader."""
    monkeypatch.setattr(ytdlp, "executable", lambda _settings: [sys.executable, str(FAKE)])
    from reclip import service as service_module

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
    raise AssertionError(f"job {job_id} did not settle: {service.status(job_id)}")


@pytest.fixture
def argv_log(tmp_path, monkeypatch):
    path = tmp_path / "argv.log"
    monkeypatch.setenv("FAKE_YTDLP_ARGV_FILE", str(path))
    return path


def test_download_completes_and_moves_the_file(engine, settings, store, argv_log):
    job = engine.create({"url": "https://example.com/v", "format": "video"})
    status = _wait(engine, job["job_id"])

    assert status["state"] == "completed"
    assert status["filename"] == "Fake Video.mp4"
    assert status["size_bytes"] == 2048
    assert status["progress"] is not None

    stored = settings.download_dir / store.get(job["job_id"])["final_relpath"]
    assert stored.exists()
    assert engine.file_path(job["job_id"]) == stored.resolve()
    # The working directory is removed once the media has been moved out.
    assert not (settings.download_dir / ".incoming" / job["job_id"]).exists()


def test_download_argv_is_injection_safe(engine, argv_log):
    job = engine.create({"url": "https://example.com/v", "format": "video"})
    _wait(engine, job["job_id"])
    commands = [json.loads(line) for line in argv_log.read_text().splitlines()]
    download = [cmd for cmd in commands if "-f" in cmd][0]
    assert download[-2:] == ["--", "https://example.com/v"]
    assert "--ignore-config" in download
    assert "--continue" in download
    assert "--no-playlist" in download


def test_progress_reaches_the_database(engine, settings):
    job = engine.create({"url": "https://example.com/v", "format": "video"})
    seen = []
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        status = engine.status(job["job_id"])
        progress = status.get("progress") or {}
        if progress.get("downloaded_bytes") is not None:
            seen.append(progress)
        if status["state"] == "completed":
            break
        time.sleep(0.01)
    assert seen, "no progress snapshot was persisted"
    # Progress is persisted while the transfer is in flight and, once yt-dlp
    # reports completion, shows a full bar rather than resetting to unknown.
    assert any(item.get("percent") is not None for item in seen)
    assert status["progress"]["percent"] == 100.0


def test_failure_records_the_ytdlp_error_and_keeps_the_files(engine, settings, monkeypatch):
    monkeypatch.setenv("FAKE_YTDLP_MODE", "partial")
    job = engine.create({"url": "https://example.com/v", "format": "video"})
    status = _wait(engine, job["job_id"])

    assert status["state"] == "failed"
    assert "connection reset" in status["error"].lower()
    # The partial file survives so that a resume can pick it up.
    incoming = settings.download_dir / ".incoming" / job["job_id"]
    assert incoming.exists()
    assert list(incoming.iterdir())


def test_resume_continues_a_partial_download(engine, settings, monkeypatch, argv_log):
    monkeypatch.setenv("FAKE_YTDLP_MODE", "partial")
    job = engine.create({"url": "https://example.com/v", "format": "video"})
    assert _wait(engine, job["job_id"])["state"] == "failed"

    monkeypatch.setenv("FAKE_YTDLP_MODE", "resume")
    monkeypatch.setenv("FAKE_YTDLP_BYTES", "1000")
    engine.resume(job["job_id"])
    status = _wait(engine, job["job_id"])

    assert status["state"] == "completed"
    assert status["size_bytes"] == 1016  # the 16 partial bytes were kept
    assert len(engine.store.attempts(job["job_id"])) == 2


def test_restart_discards_partial_files(engine, settings, monkeypatch):
    monkeypatch.setenv("FAKE_YTDLP_MODE", "partial")
    job = engine.create({"url": "https://example.com/v", "format": "video"})
    _wait(engine, job["job_id"])
    incoming = settings.download_dir / ".incoming" / job["job_id"]
    assert incoming.exists()

    monkeypatch.setenv("FAKE_YTDLP_MODE", "ok")
    monkeypatch.setenv("FAKE_YTDLP_BYTES", "512")
    engine.restart(job["job_id"])
    status = _wait(engine, job["job_id"])
    assert status["state"] == "completed"
    assert status["size_bytes"] == 512


def test_cancelling_stops_the_child_and_keeps_the_job_resumable(engine, settings, monkeypatch):
    monkeypatch.setenv("FAKE_YTDLP_MODE", "stall")
    job = engine.create({"url": "https://example.com/v", "format": "video"})
    job_id = job["job_id"]

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if engine.status(job_id)["state"] == "downloading":
            break
        time.sleep(0.02)

    engine.cancel(job_id)
    status = _wait(engine, job_id)
    assert status["state"] == "cancelled"
    assert status["can_resume"] is True
    assert status["status"] == "error"


def test_a_stalled_download_hits_its_deadline(engine, settings, monkeypatch):
    import dataclasses

    engine.settings = dataclasses.replace(  # noqa: SLF001 - test seam
        settings, prepare_timeout=1.0, idle_timeout=1.0, attempt_timeout=2.0
    )
    monkeypatch.setenv("FAKE_YTDLP_MODE", "stall")
    job = engine.create({"url": "https://example.com/v", "format": "video"})
    started = time.monotonic()
    status = _wait(engine, job["job_id"], timeout=40)
    assert status["state"] == "failed"
    assert "stalled" in status["error"].lower() or "timed out" in status["error"].lower()
    assert time.monotonic() - started < 30


def test_audio_download_uses_the_audio_command(engine, settings, argv_log):
    job = engine.create({"url": "https://example.com/v", "format": "audio"})
    status = _wait(engine, job["job_id"])
    assert status["state"] == "completed"
    assert status["filename"].endswith(".mp3")
    commands = [json.loads(line) for line in argv_log.read_text().splitlines()]
    download = [cmd for cmd in commands if "-f" in cmd][0]
    assert "-x" in download and "mp3" in download


def test_concurrent_downloads_stay_isolated(engine, settings, store):
    jobs = [
        engine.create({"url": f"https://example.com/v{index}", "format": "video"})
        for index in range(3)
    ]
    for job in jobs:
        assert _wait(engine, job["job_id"])["state"] == "completed"
    stored = {path.name for path in settings.download_dir.glob("*.mp4")}
    assert stored == {store.get(job["job_id"])["final_relpath"] for job in jobs}


def test_a_title_with_a_newline_produces_a_safe_filename(engine, monkeypatch):
    monkeypatch.setenv("FAKE_YTDLP_TITLE", "Line one\nLine two")
    job = engine.create({"url": "https://example.com/v", "format": "video"})
    status = _wait(engine, job["job_id"])
    assert status["state"] == "completed"
    assert "\n" not in status["filename"]
    assert status["filename"] == "Line one Line two.mp4"


def test_recovery_marks_an_interrupted_job_resumable(settings):
    settings.ensure_directories()
    store = JobStore(settings.db_path)
    store.initialize()
    store.create(
        "f" * 32,
        source_url="https://example.com/v",
        title="t", uploader=None, duration=None, format_choice="video",
        requested_format_id=None, playlist_index=None, plan={"format_selector": "137+140"},
    )
    store.begin_attempt("f" * 32)
    store.set_state("f" * 32, "downloading")
    assert store.recover() == ["f" * 32]
    assert store.get("f" * 32)["state"] == "interrupted"
