"""Retention must never destroy a permanent media library.

Regression suite for the NAS scenario: the download root is bind-mounted from
a NAS and may contain pre-existing media that ReClip never wrote, while the
SQLite database lives on a separate local volume and can be lost or recreated.
Every sweep, startup and container recreation must leave such files alone.
"""

import dataclasses
import time
from pathlib import Path

import pytest

from reclip.config import ConfigError, load_settings
from reclip.retention import RetentionSweeper
from reclip.store import JobStore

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


def _nas_library(download_dir: Path) -> dict[str, Path]:
    """A download root that looks like a used NAS share: media ReClip never
    tracked, in both the new and the legacy naming conventions."""
    files = {
        "holiday 2023.mp4": download_dir / "holiday 2023.mp4",
        "new-style": download_dir / f"Some Video [{'1' * 32}].mkv",
        "legacy-style": download_dir / f"{'2' * 32}.mp4",
        "legacy-thumb": download_dir / f"{'2' * 32}-thumb.jpg",
        "notes": download_dir / "notes.txt",
    }
    for path in files.values():
        path.write_bytes(b"precious media")
    incoming = download_dir / ".incoming" / ("3" * 32)
    incoming.mkdir(parents=True)
    (incoming / "media.mp4.part").write_bytes(b"partial")
    files["incoming-dir"] = incoming
    return files


def _sweeper(settings, store, **overrides):
    return RetentionSweeper(dataclasses.replace(settings, **overrides), store)


def test_preexisting_media_survives_a_sweep_with_retention_and_quota_on(settings, store):
    files = _nas_library(settings.download_dir)
    # Aggressive retention and a tiny quota: only *tracked* completed media may
    # ever be expired, and there is none here.
    sweeper = _sweeper(settings, store, retention_hours=0.1, max_storage_bytes=1)
    result = sweeper.sweep()

    assert result["expired"] == 0
    assert result["stray_files"] == 0
    assert result["orphans"] == 0
    for key, path in files.items():
        assert path.exists(), f"{key} was deleted by the sweeper"
    assert len(result["untracked"]) == len(files)


def test_preexisting_media_survives_database_loss_and_container_recreation(settings):
    """A brand-new database on the same download root must not touch anything."""
    settings.ensure_directories()
    files = _nas_library(settings.download_dir)

    # Simulate the database volume being wiped: a fresh store, same media dir.
    fresh_store = JobStore(settings.data_dir / "recreated.sqlite3")
    fresh_store.initialize()

    sweeper = _sweeper(settings, fresh_store, retention_hours=0.1,
                       max_storage_bytes=1)
    result = sweeper.sweep()
    assert result["stray_files"] == 0 and result["orphans"] == 0
    for key, path in files.items():
        assert path.exists(), f"{key} did not survive database loss"


def test_interrupted_finalization_is_kept_and_reported(settings, store):
    """A crash between the finalizing rename and the row write leaves a
    complete file that only this job's row can explain: keep and report it."""
    job_id = "4" * 32
    store.create(
        job_id, source_url="https://example.com/v", title="Half Done",
        uploader=None, duration=None, format_choice="mp4",
        requested_format_id=None, playlist_index=None, plan=PLAN,
    )
    store.set_state(job_id, "interrupted")
    orphaned = settings.download_dir / f"Half Done [{job_id}].mp4"
    orphaned.write_bytes(b"finished bytes, lost row write")

    result = _sweeper(settings, store, retention_hours=0.1, max_storage_bytes=1).sweep()

    assert orphaned.exists(), "an interrupted finalization was deleted"
    assert result["stray_files"] == 0
    assert orphaned.name in result["untracked"]
    assert store.get(job_id)["state"] == "interrupted"


def test_referenced_title_based_files_are_not_untracked(settings, store):
    job_id = "5" * 32
    name = f"Real Video [{job_id}].mp4"
    (settings.download_dir / name).write_bytes(b"x")
    store.create(
        job_id, source_url="https://example.com/v", title="Real Video",
        uploader=None, duration=None, format_choice="mp4",
        requested_format_id=None, playlist_index=None, plan=PLAN,
    )
    store.finish(job_id, "completed", final_relpath=name, size_bytes=1)

    result = _sweeper(settings, store).sweep()
    assert (settings.download_dir / name).exists()
    assert name not in result["untracked"]


def test_opt_in_flag_removes_only_files_the_database_proves_are_deleted(settings, store):
    """RECLIP_DELETE_UNTRACKED=1 may remove a deleted job's leftover, but a
    file whose job id has no row (database loss) is still untouchable."""
    deleted_id = "6" * 32
    store.create(
        deleted_id, source_url="https://example.com/v", title="Gone",
        uploader=None, duration=None, format_choice="mp4",
        requested_format_id=None, playlist_index=None, plan=PLAN,
    )
    store.set_state(deleted_id, "failed")
    assert store.begin_delete(deleted_id)
    store.finish_delete(deleted_id)
    leftover = settings.download_dir / f"Gone [{deleted_id}].mp4"
    leftover.write_bytes(b"x")
    old = time.time() - 10000
    import os

    os.utime(leftover, (old, old))

    untracked_id = "7" * 32
    untracked = settings.download_dir / f"User File [{untracked_id}].mp4"
    untracked.write_bytes(b"precious")
    os.utime(untracked, (old, old))

    opt_in = dataclasses.replace(settings, delete_untracked=True)
    result = _sweeper(opt_in, store).sweep()

    assert result["stray_files"] == 1
    assert not leftover.exists()
    assert untracked.exists(), "deleted without a database row proving ownership"
    assert untracked.name in result["untracked"]

    # And with the flag left at its default, even the deleted job's leftover
    # is only reported.
    leftover2 = settings.download_dir / f"Gone [{deleted_id}] (1).mp4"
    leftover2.write_bytes(b"x")
    os.utime(leftover2, (old, old))
    result = _sweeper(settings, store).sweep()
    assert result["stray_files"] == 0
    assert leftover2.exists()


# -- the setting ------------------------------------------------------------


def test_delete_untracked_defaults_to_false(monkeypatch):
    monkeypatch.delenv("RECLIP_DELETE_UNTRACKED", raising=False)
    assert load_settings().delete_untracked is False


@pytest.mark.parametrize("raw,expected", [
    ("1", True), ("true", True), ("on", True),
    ("0", False), ("false", False), ("off", False),
])
def test_delete_untracked_parses_booleans(monkeypatch, raw, expected):
    monkeypatch.setenv("RECLIP_DELETE_UNTRACKED", raw)
    assert load_settings().delete_untracked is expected


def test_delete_untracked_rejects_garbage(monkeypatch):
    monkeypatch.setenv("RECLIP_DELETE_UNTRACKED", "nuke")
    with pytest.raises(ConfigError):
        load_settings()
