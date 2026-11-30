"""The job database: lifecycle, attempts, recovery and pagination."""

import time

import pytest

from reclip.store import JobStore, JobStoreError, encode_cursor, decode_cursor

JOB = "a" * 32


def _create(store, job_id=JOB, **overrides):
    fields = {
        "source_url": "https://example.com/v",
        "title": "Title",
        "uploader": "Uploader",
        "duration": 12.5,
        "format_choice": "video",
        "requested_format_id": None,
        "playlist_index": None,
        "plan": {"format_selector": "137+140"},
    }
    fields.update(overrides)
    return store.create(job_id, **fields)


def test_initialize_is_idempotent(settings):
    settings.ensure_directories()
    first = JobStore(settings.db_path)
    first.initialize()
    second = JobStore(settings.db_path)
    second.initialize()
    assert second.get(JOB) is None


def test_create_and_read_roundtrip(store):
    job = _create(store)
    assert job["state"] == "preparing"
    assert job["attempt_no"] == 0
    assert job["plan_json"] == {"format_selector": "137+140"}
    assert job["title"] == "Title"


def test_unknown_fields_are_refused(store):
    _create(store)
    with pytest.raises(JobStoreError):
        store.update(JOB, not_a_column=1)


def test_unknown_state_is_refused(store):
    _create(store)
    with pytest.raises(JobStoreError):
        store.set_state(JOB, "banana")


def test_attempt_numbers_increase(store):
    _create(store)
    assert store.begin_attempt(JOB) == 1
    store.finish_attempt(JOB, 1, "failed")
    assert store.begin_attempt(JOB) == 2
    assert [row["attempt_no"] for row in store.attempts(JOB)] == [1, 2]


def test_beginning_an_attempt_clears_the_previous_error(store):
    _create(store)
    store.finish(JOB, "failed", error_code="x", error_message="boom")
    store.begin_attempt(JOB)
    job = store.get(JOB)
    assert job["error_message"] is None
    assert job["state"] == "preparing"


def test_finish_attempt_only_applies_to_a_running_attempt(store):
    _create(store)
    store.begin_attempt(JOB)
    assert store.finish_attempt(JOB, 1, "failed") is True
    assert store.finish_attempt(JOB, 1, "failed") is False


def test_finish_requires_a_terminal_state(store):
    _create(store)
    with pytest.raises(JobStoreError):
        store.finish(JOB, "downloading")


def test_finish_stamps_the_finish_time(store):
    _create(store)
    job = store.finish(JOB, "completed")
    assert job["finished_at"] is not None


def test_listing_is_newest_first_and_paginates(store):
    for index in range(5):
        _create(store, job_id=f"{index:032x}")
    first_page, cursor = store.list(limit=2)
    assert len(first_page) == 2
    assert cursor is not None
    second_page, _ = store.list(limit=2, cursor=cursor)
    assert len(second_page) == 2
    assert {job["job_id"] for job in first_page} & {job["job_id"] for job in second_page} == set()


def test_invalid_cursor_is_rejected():
    with pytest.raises(ValueError):
        decode_cursor("not-a-cursor")
    with pytest.raises(ValueError):
        decode_cursor("x" * 300)


def test_cursor_roundtrip():
    cursor = encode_cursor(1234.5, JOB)
    assert decode_cursor(cursor) == (1234.5, JOB)


def test_recovery_marks_running_jobs_interrupted(store):
    _create(store)
    store.begin_attempt(JOB)
    store.set_state(JOB, "downloading")
    recovered = store.recover()
    assert recovered == [JOB]
    job = store.get(JOB)
    assert job["state"] == "interrupted"
    assert job["error_code"] == "interrupted"
    assert store.attempts(JOB)[0]["outcome"] == "interrupted"


def test_recovery_settles_a_cancelling_job_as_cancelled(store):
    _create(store)
    store.begin_attempt(JOB)
    store.set_state(JOB, "cancelling")
    store.recover()
    assert store.get(JOB)["state"] == "cancelled"


def test_recovery_leaves_finished_jobs_alone(store):
    _create(store)
    store.begin_attempt(JOB)
    store.finish(JOB, "completed")
    assert store.recover() == []
    assert store.get(JOB)["state"] == "completed"


def test_delete_clears_personal_data_but_keeps_the_row(store):
    _create(store)
    store.begin_attempt(JOB)
    store.finish(JOB, "completed", final_relpath="x.mp4", filename="x.mp4")
    assert store.begin_delete(JOB) is True
    assert store.get(JOB)["state"] == "deleting"
    assert store.finish_delete(JOB) is True
    job = store.get(JOB)
    assert job["state"] == "deleted"
    assert job["title"] is None
    assert job["source_url"] is None
    assert job["final_relpath"] is None
    assert store.attempts(JOB) == []


def test_delete_is_refused_while_a_job_is_active(store):
    _create(store)
    store.set_state(JOB, "downloading")
    assert store.begin_delete(JOB) is False


def test_active_count_tracks_running_jobs(store):
    _create(store, job_id="1" * 32)
    store.set_state("1" * 32, "downloading")
    assert store.count_active() == 1
    store.finish("1" * 32, "completed")
    assert store.count_active() == 0
    assert store.active_jobs() == []


def test_terminal_jobs_older_than_filters_by_finish_time(store):
    _create(store, job_id="1" * 32)
    store.finish("1" * 32, "completed")
    store.update("1" * 32, finished_at=time.time() - 10000)
    assert store.terminal_jobs_older_than(time.time() - 100) != []
    assert store.terminal_jobs_older_than(time.time() - 20000) == []


def test_service_meta_roundtrip(store):
    assert store.meta_get("runtime_epoch") is None
    store.meta_set("runtime_epoch", "abc")
    store.meta_set("runtime_epoch", "def")
    assert store.meta_get("runtime_epoch") == "def"
