"""Physical on-disk filenames: ``Title [job_id].ext`` in the download root.

Regression coverage for the naming convention change: the media file keeps its
real extension, carries the job id so it can never collide, is recorded in
``final_relpath``, and an unrelated pre-existing file at the target name is
never overwritten. Legacy ``job_id.ext`` rows and files keep working untouched.
"""

import sys
import time
from pathlib import Path

import pytest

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


def _wait(service, job_id, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = service.status(job_id)
        if status["state"] in {"completed", "failed", "cancelled"}:
            return status
        time.sleep(0.02)
    raise AssertionError("job did not settle")


def test_completed_media_is_stored_as_title_job_id_ext(engine, settings, store):
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    job_id = job["job_id"]
    status = _wait(engine, job_id)

    assert status["state"] == "completed"
    expected = f"Fake Video [{job_id}].mp4"
    row = store.get(job_id)
    assert row["final_relpath"] == expected, "the physical name must be recorded"
    stored = settings.download_dir / expected
    assert stored.is_file()
    assert engine.file_path(job_id) == stored.resolve()
    # The browser-facing name keeps the old, job-id-free shape.
    assert status["filename"] == "Fake Video.mp4"
    # Partials never left the .incoming working directory behind.
    assert not (settings.download_dir / ".incoming" / job_id).exists()


def test_physical_name_preserves_the_actual_extension(engine, settings, store):
    job = engine.create({"url": "https://example.com/v", "format": "mkv"})
    job_id = job["job_id"]
    status = _wait(engine, job_id)

    assert status["state"] == "completed"
    assert store.get(job_id)["final_relpath"] == f"Fake Video [{job_id}].mkv"
    assert (settings.download_dir / f"Fake Video [{job_id}].mkv").is_file()
    assert status["filename"].endswith(".mkv")


def test_physical_name_sanitizes_a_hostile_title(engine, settings, store, monkeypatch):
    monkeypatch.setenv("FAKE_YTDLP_TITLE", 'a/b: "c"\nd..')
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    job_id = job["job_id"]
    status = _wait(engine, job_id)

    assert status["state"] == "completed"
    relpath = store.get(job_id)["final_relpath"]
    assert relpath == f'a_b_ "c" d [{job_id}].mp4'.replace('"', "_")
    assert "/" not in relpath and "\\" not in relpath and "\n" not in relpath
    assert (settings.download_dir / relpath).is_file()


def test_finalize_never_overwrites_an_unrelated_existing_file(engine, settings, store):
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    job_id = job["job_id"]
    # Pre-existing media at the exact target name that no database row
    # references (e.g. a file copied onto the NAS by hand).
    blocker = settings.download_dir / f"Fake Video [{job_id}].mp4"
    blocker.write_bytes(b"precious")

    status = _wait(engine, job_id)

    assert status["state"] == "completed"
    assert blocker.read_bytes() == b"precious", "an unrelated file was overwritten"
    relpath = store.get(job_id)["final_relpath"]
    assert relpath == f"Fake Video [{job_id}] (1).mp4"
    assert (settings.download_dir / relpath).is_file()


def test_a_row_referenced_file_may_be_replaced_by_its_own_job(engine, settings, store):
    """Re-finalizing a job whose row already points at the file is safe."""
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    job_id = job["job_id"]
    _wait(engine, job_id)
    relpath = store.get(job_id)["final_relpath"]
    # Simulate a crash after the rename but before the row settled, then a
    # resume that re-finalizes onto the same name.
    store.update(job_id, final_relpath=None, state="interrupted")
    (settings.download_dir / relpath).write_bytes(b"old")
    store.update(job_id, final_relpath=relpath)

    target_name, target = engine._physical_target(
        settings.download_dir.resolve(), store.get(job_id), job_id, ".mp4"
    )
    assert target_name == relpath


def test_legacy_job_id_named_files_still_serve_and_are_not_renamed(engine, settings, store):
    """Rows and files from before the naming change keep working as they are."""
    job_id = "c" * 32
    legacy = settings.download_dir / f"{job_id}.mp4"
    legacy.write_bytes(b"x")
    store.create(
        job_id, source_url="https://example.com/v", title="Old", uploader=None,
        duration=None, format_choice="mp4", requested_format_id=None,
        playlist_index=None, plan=PLAN,
    )
    store.finish(job_id, "completed", final_relpath=f"{job_id}.mp4",
                 filename=f"Old {job_id}.mp4", size_bytes=1)

    assert engine.file_path(job_id) == legacy.resolve()
    assert engine.history()[0]["available"] is True

    # Startup recovery must not rename or move existing media.
    engine.recover()
    assert legacy.is_file()
    assert store.get(job_id)["final_relpath"] == f"{job_id}.mp4"
