"""HTTP behaviour: contract compatibility, validation and error mapping."""

import time

import pytest

from reclip import service as service_module
from reclip import ytdlp
from reclip.process import ProcessCancelled
from reclip.ytdlp import DownloadOutcome, ProbeResult


@pytest.fixture
def fake_engine(monkeypatch, sample_info):
    """Replace yt-dlp with a stub that writes a tiny 'media' file."""
    calls = {}

    def fetch_info(settings, url):
        calls.setdefault("probe", []).append(url)
        return ProbeResult(info=sample_info, entries=[sample_info])

    def run_download(settings, plan, task_dir, *, on_event, cancel_event=None,
                     playlist_item=None):
        calls.setdefault("download", []).append(plan["format_selector"])
        target = task_dir / "media.mp4"
        target.write_bytes(b"\x00" * 32)
        on_event({"kind": "final", "path": str(target)})
        return DownloadOutcome(exit_code=0, reported_path=str(target), error_message=None)

    monkeypatch.setattr(ytdlp, "fetch_info", fetch_info)
    monkeypatch.setattr(service_module.ytdlp, "run_download", run_download)
    return calls


def _wait(client, job_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        payload = client.get(f"/api/status/{job_id}").get_json()
        if payload["state"] in {"completed", "failed", "cancelled"}:
            return payload
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not settle")


def test_index_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b"ReClip" in response.data or b"reclip" in response.data.lower()


def test_healthz_reports_dependencies(client):
    payload = client.get("/healthz").get_json()
    assert payload["status"] == "ok"
    assert payload["ffmpeg"] in {True, False}


def test_info_returns_the_original_contract(client, fake_engine):
    payload = client.post("/api/info", json={"url": "https://example.com/v"}).get_json()
    assert payload["title"] == "Sample"
    assert payload["uploader"] == ""
    assert {"id", "label", "height"} <= set(payload["formats"][0])
    assert "compatible" in payload["formats"][0]


def test_info_rejects_option_like_url(client):
    response = client.post("/api/info", json={"url": "--exec=touch /tmp/x"})
    assert response.status_code == 400
    assert response.get_json()["code"] == "invalid_request"


def test_non_json_body_is_a_400_not_a_500(client):
    response = client.post("/api/info", data="not json", content_type="text/plain")
    assert response.status_code == 400


def test_missing_url_is_rejected(client):
    response = client.post("/api/download", json={})
    assert response.status_code == 400


def test_unsupported_format_is_rejected(client, fake_engine):
    response = client.post("/api/download", json={"url": "https://example.com/v",
                                                  "format": "exe"})
    assert response.status_code == 400


def test_download_runs_to_completion(client, fake_engine, settings, store):
    response = client.post("/api/download", json={"url": "https://example.com/v",
                                                  "format": "video"})
    assert response.status_code == 200
    job_id = response.get_json()["job_id"]
    final = _wait(client, job_id)
    assert final["state"] == "completed"
    assert final["filename"] == "Sample.mp4"
    assert final["size_bytes"] == 32
    assert (settings.download_dir / store.get(job_id)["final_relpath"]).exists()
    # The per-job working directory is removed once the file is moved out.
    assert not (settings.download_dir / ".incoming" / job_id).exists()


def test_status_is_backward_compatible(client, fake_engine):
    job_id = client.post("/api/download", json={"url": "https://example.com/v"}).get_json()["job_id"]
    payload = _wait(client, job_id)
    assert payload["status"] == "done"
    assert "error" in payload and "filename" in payload


def test_file_download_sets_a_safe_content_disposition(client, fake_engine, sample_info,
                                                       monkeypatch):
    monkeypatch.setattr(ytdlp, "fetch_info",
                        lambda s, u: ProbeResult(info=sample_info, entries=[sample_info]))
    job_id = client.post("/api/download", json={"url": "https://example.com/v"}).get_json()["job_id"]
    _wait(client, job_id)
    response = client.get(f"/api/file/{job_id}")
    assert response.status_code == 200
    disposition = response.headers["Content-Disposition"]
    assert "\n" not in disposition and "\r" not in disposition


def test_file_is_404_before_completion(client):
    response = client.get(f"/api/file/{'a' * 32}")
    assert response.status_code == 404


def test_file_rejects_a_malformed_job_id(client):
    assert client.get("/api/status/../../etc/passwd").status_code in {404, 400}
    assert client.get("/api/file/short").status_code == 400


def test_unknown_job_is_404(client):
    assert client.get(f"/api/status/{'b' * 32}").status_code == 404


def test_jobs_listing_paginates(client, fake_engine):
    for _ in range(3):
        client.post("/api/download", json={"url": "https://example.com/v"})
    payload = client.get("/api/jobs?limit=2").get_json()
    assert len(payload["jobs"]) == 2
    assert payload["next_cursor"]


def test_playlist_returns_urls(client, monkeypatch):
    monkeypatch.setattr(ytdlp, "fetch_playlist",
                        lambda settings, url: ["https://example.com/a"])
    payload = client.post("/api/playlist", json={"url": "https://example.com/list"}).get_json()
    assert payload == {"urls": ["https://example.com/a"]}


def test_cancel_settles_the_job(client, monkeypatch, sample_info, settings):
    monkeypatch.setattr(ytdlp, "fetch_info",
                        lambda s, u: ProbeResult(info=sample_info, entries=[sample_info]))

    def blocking_download(settings, plan, task_dir, *, on_event, cancel_event=None,
                          playlist_item=None):
        for _ in range(600):
            if cancel_event is not None and cancel_event.is_set():
                raise ProcessCancelled()
            time.sleep(0.01)
        return DownloadOutcome(0, None, None)

    monkeypatch.setattr(service_module.ytdlp, "run_download", blocking_download)
    job_id = client.post("/api/download", json={"url": "https://example.com/v"}).get_json()["job_id"]
    time.sleep(0.1)
    response = client.post(f"/api/jobs/{job_id}/cancel")
    assert response.status_code == 200
    final = _wait(client, job_id)
    assert final["state"] == "cancelled"
    assert final["status"] == "error"
    assert final["can_resume"] is True


def test_cancel_of_a_finished_job_conflicts(client, fake_engine):
    job_id = client.post("/api/download", json={"url": "https://example.com/v"}).get_json()["job_id"]
    _wait(client, job_id)
    assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 409


def test_delete_removes_the_file(client, fake_engine, settings, store):
    job_id = client.post("/api/download", json={"url": "https://example.com/v"}).get_json()["job_id"]
    _wait(client, job_id)
    stored = settings.download_dir / store.get(job_id)["final_relpath"]
    assert stored.exists()
    assert client.delete(f"/api/jobs/{job_id}").status_code == 200
    assert not stored.exists()
    assert client.get(f"/api/status/{job_id}").get_json()["state"] == "deleted"


def test_resume_requires_a_stopped_job(client, fake_engine):
    job_id = client.post("/api/download", json={"url": "https://example.com/v"}).get_json()["job_id"]
    _wait(client, job_id)
    assert client.post(f"/api/jobs/{job_id}/resume").status_code == 409


def test_security_headers_are_present(client):
    response = client.get("/")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_batch_endpoint_validates_and_reports_per_url(client, fake_engine):
    payload = client.post("/api/batch/download", json={
        "urls": ["https://example.com/a", "--exec=bad"],
        "format": "video",
    }).get_json()
    assert len(payload["jobs"]) == 2
    assert "job_id" in payload["jobs"][0]
    assert "error" in payload["jobs"][1]


def test_batch_size_is_bounded(client, fake_engine):
    urls = [f"https://example.com/{index}" for index in range(60)]
    assert client.post("/api/batch/download", json={"urls": urls}).status_code == 400
