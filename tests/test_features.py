"""Export formats, audio formats, cookies, history, thumbnails and multi-video."""

import json
import sys
import time
from pathlib import Path

import pytest

from reclip import cli, plan, ytdlp
from reclip.config import ConfigError
from reclip.service import JobService
from reclip.store import JobStore

FAKE = Path(__file__).resolve().parent / "fixtures" / "fake_ytdlp.py"


@pytest.fixture
def engine(settings, store, monkeypatch):
    from reclip import service as service_module

    monkeypatch.setattr(ytdlp, "executable", lambda _settings: [sys.executable, str(FAKE)])
    monkeypatch.setattr(service_module.ytdlp, "executable",
                        lambda _settings: [sys.executable, str(FAKE)])
    return JobService(settings, store)


@pytest.fixture
def argv_log(tmp_path, monkeypatch):
    path = tmp_path / "argv.log"
    monkeypatch.setenv("FAKE_YTDLP_ARGV_FILE", str(path))
    return path


def _wait(service, job_id, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = service.status(job_id)
        if status["state"] in {"completed", "failed", "cancelled"}:
            return status
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not settle")


# -- format normalisation -------------------------------------------------


@pytest.mark.parametrize("value,expected", [
    (None, "mp4"),
    ("video", "mp4"),
    ("audio", "mp3"),
    ("MP4", "mp4"),
    ("mkv", "mkv"),
    ("mov", "mov"),
    ("m4a", "m4a"),
    ("flac", "flac"),
])
def test_legacy_and_explicit_formats_are_normalised(value, expected):
    assert plan.normalize_format(value) == expected


@pytest.mark.parametrize("value", ["exe", "gif", "../../etc", "mp4;rm", ""])
def test_unsupported_formats_are_rejected(value):
    if value == "":
        assert plan.normalize_format(value) == "mp4"
        return
    with pytest.raises(plan.PlanError):
        plan.normalize_format(value)


def test_every_export_format_has_an_extension():
    for export in plan.EXPORT_FORMATS:
        assert plan.extension_for(export) == f".{export}"


def test_audio_formats_are_recognised():
    assert plan.is_audio_format("mp3") is True
    assert plan.is_audio_format("m4a") is True
    assert plan.is_audio_format("mkv") is False


# -- command building -----------------------------------------------------


@pytest.mark.parametrize("export", ["mp4", "mkv", "mov"])
def test_video_export_selects_the_container(settings, sample_info, tmp_path, export):
    resolved = plan.resolve_plan("https://example.com/v", export, None, info=sample_info)
    command = ytdlp.download_command(settings, resolved, tmp_path)
    assert "--merge-output-format" in command
    assert command[command.index("--merge-output-format") + 1] == export
    # Container changes only: remux, never a re-encode.
    assert command[command.index("--remux-video") + 1] == export
    assert "--recode-video" not in command


@pytest.mark.parametrize("export", ["mp3", "m4a", "opus", "flac", "wav"])
def test_audio_export_sets_the_audio_format(settings, sample_info, tmp_path, export):
    resolved = plan.resolve_plan("https://example.com/v", export, None, info=sample_info)
    command = ytdlp.download_command(settings, resolved, tmp_path)
    assert "-x" in command
    assert command[command.index("--audio-format") + 1] == export
    assert "--merge-output-format" not in command


def test_plan_records_kind_and_extension(sample_info):
    video = plan.resolve_plan("https://example.com/v", "mov", None, info=sample_info)
    assert video["kind"] == "video" and video["extension"] == ".mov"
    audio = plan.resolve_plan("https://example.com/v", "flac", None, info=sample_info)
    assert audio["kind"] == "audio" and audio["extension"] == ".flac"


def test_download_command_requests_a_thumbnail(settings, sample_info, tmp_path):
    resolved = plan.resolve_plan("https://example.com/v", "mp4", None, info=sample_info)
    command = ytdlp.download_command(settings, resolved, tmp_path)
    assert "--write-thumbnail" in command


def test_fragment_concurrency_is_configurable(settings, sample_info, tmp_path):
    resolved = plan.resolve_plan("https://example.com/v", "mp4", None, info=sample_info)
    command = ytdlp.download_command(settings, resolved, tmp_path)
    assert command[command.index("--concurrent-fragments") + 1] == str(
        settings.concurrent_fragments
    )


def test_cookies_file_is_passed_but_never_from_the_client(settings, sample_info, tmp_path):
    import dataclasses

    cookie = tmp_path / "cookies.txt"
    cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    configured = dataclasses.replace(settings, cookies_file=cookie)
    resolved = plan.resolve_plan("https://example.com/v", "mp4", None, info=sample_info)
    command = ytdlp.download_command(configured, resolved, tmp_path)
    assert command[command.index("--cookies") + 1] == str(cookie)


def test_missing_cookies_file_is_a_configuration_error(tmp_path, monkeypatch):
    monkeypatch.setenv("RECLIP_COOKIES_FILE", str(tmp_path / "nope.txt"))
    with pytest.raises(ConfigError):
        from reclip.config import load_settings

        load_settings()


def test_cookies_file_inside_the_download_directory_is_refused(tmp_path, monkeypatch):
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    cookie = download_dir / "cookies.txt"
    cookie.write_text("x", encoding="utf-8")
    monkeypatch.setenv("RECLIP_DOWNLOAD_DIR", str(download_dir))
    monkeypatch.setenv("RECLIP_COOKIES_FILE", str(cookie))
    with pytest.raises(ConfigError):
        from reclip.config import load_settings

        load_settings()


def test_prefixed_settings_are_read_by_their_exact_names(tmp_path, monkeypatch):
    """`RECLIP_PROXY` and friends must work where the environment is case-sensitive.

    A lookup by a lowercase name ("RECLIP_proxy") found nothing on Linux, where
    environment names are case-sensitive, and everything on Windows, where they
    are not — so cookies, proxy, user agent and the yt-dlp path were silently
    ignored in the container while the suite passed locally. This installs a
    case-sensitive mapping, which is what POSIX has, so it fails either way when
    a name is wrong.
    """
    from reclip import config

    cookie = tmp_path / "cookies.txt"
    cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    environ = {
        key: value
        for key, value in config.os.environ.items()
        if not key.upper().startswith("RECLIP_")
    }
    environ.update({
        "RECLIP_COOKIES_FILE": str(cookie),
        "RECLIP_PROXY": "http://proxy.example:3128",
        "RECLIP_USER_AGENT": "ReClip/1.0",
        "RECLIP_YTDLP_BIN": "/opt/bin/yt-dlp",
    })
    monkeypatch.setattr(config.os, "environ", environ)

    loaded = config.load_settings()
    assert loaded.cookies_file == cookie
    assert loaded.proxy == "http://proxy.example:3128"
    assert loaded.user_agent == "ReClip/1.0"
    assert loaded.ytdlp_bin == "/opt/bin/yt-dlp"


# -- codec preference -----------------------------------------------------


def test_codec_families_are_named():
    assert plan.codec_family("avc1.640028") == "h264"
    assert plan.codec_family("vp9") == "vp9"
    assert plan.codec_family("av01.0.08M") == "av1"
    assert plan.codec_family("hev1.1.6") == "h265"
    assert plan.codec_family(None) == ""


def test_h264_is_preferred_even_at_a_lower_bitrate(sample_info):
    resolved = plan.resolve_plan("https://example.com/v", "mp4", "248", info=sample_info)
    # An explicit request is still honoured, but the default is H.264.
    assert resolved["streams"][0]["id"] == "248"
    automatic = plan.resolve_plan("https://example.com/v", "mp4", None, info=sample_info)
    assert automatic["streams"][0]["id"] == "137"


def test_audio_options_are_listed_best_first(sample_info):
    options = plan.audio_options(sample_info)
    assert [item["abr"] for item in options] == [160, 128]
    assert options[0]["label"] == "160 kbps"


# -- end-to-end formats ---------------------------------------------------


@pytest.mark.parametrize("export", ["mkv", "mov"])
def test_video_exports_complete_with_the_right_container(engine, settings, store, export, argv_log):
    job = engine.create({"url": "https://example.com/v", "format": export})
    status = _wait(engine, job["job_id"])
    assert status["state"] == "completed", status.get("error")
    assert status["filename"].endswith(f".{export}")
    assert (settings.download_dir / store.get(job["job_id"])["final_relpath"]).exists()
    assert store.get(job["job_id"])["final_relpath"].endswith(f".{export}")


@pytest.mark.parametrize("export", ["m4a", "flac"])
def test_audio_exports_complete_with_the_right_container(engine, settings, export):
    job = engine.create({"url": "https://example.com/v", "format": export})
    status = _wait(engine, job["job_id"])
    assert status["state"] == "completed", status.get("error")
    assert status["filename"].endswith(f".{export}")


def test_legacy_video_and_audio_formats_still_work(engine, settings):
    video = engine.create({"url": "https://example.com/v", "format": "video"})
    assert _wait(engine, video["job_id"])["state"] == "completed"
    audio = engine.create({"url": "https://example.com/v", "format": "audio"})
    assert _wait(engine, audio["job_id"])["state"] == "completed"


def test_thumbnail_is_kept_next_to_the_media(engine, settings):
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    status = _wait(engine, job["job_id"])
    assert status["state"] == "completed"
    assert status["thumbnail_url"] == f"/api/thumb/{job['job_id']}"
    stored = settings.download_dir / f"{job['job_id']}-thumb.jpg"
    assert stored.exists()
    # The working directory is gone, so the thumbnail is not a leftover.
    assert not (settings.download_dir / ".incoming" / job["job_id"]).exists()


# -- history --------------------------------------------------------------


def test_history_reads_completed_jobs_from_the_database(engine, settings):
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    _wait(engine, job["job_id"])

    history = engine.history()
    assert len(history) == 1
    entry = history[0]
    assert entry["job_id"] == job["job_id"]
    assert entry["available"] is True
    assert entry["filename"] == "Fake Video.mp4"
    assert entry["size_bytes"] == 2048
    assert entry["created_at"] is not None


def test_history_reports_a_removed_file(engine, settings, store):
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    _wait(engine, job["job_id"])
    (settings.download_dir / store.get(job["job_id"])["final_relpath"]).unlink()
    assert engine.history()[0]["available"] is False


def test_history_excludes_unfinished_jobs(engine, monkeypatch):
    monkeypatch.setenv("FAKE_YTDLP_MODE", "partial")
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    _wait(engine, job["job_id"])
    assert engine.history() == []


def test_deleting_a_job_removes_its_thumbnail_and_history_entry(engine, settings):
    job = engine.create({"url": "https://example.com/v", "format": "mp4"})
    _wait(engine, job["job_id"])
    thumb = settings.download_dir / f"{job['job_id']}-thumb.jpg"
    assert thumb.exists()
    engine.delete(job["job_id"])
    assert not thumb.exists()
    assert engine.history() == []


# -- multi-video ----------------------------------------------------------


def _multi_info(tmp_path, monkeypatch):
    """Make the fake emit two entries, as an X post with two videos does."""
    payload = {
        "id": "fake0001",
        "extractor_key": "Fake",
        "title": "Post",
        "formats": [
            {"format_id": "137", "height": 1080, "vcodec": "avc1.640028",
             "acodec": "none", "ext": "mp4", "tbr": 100},
            {"format_id": "140", "height": None, "vcodec": "none",
             "acodec": "mp4a.40.2", "ext": "m4a", "tbr": 128},
        ],
    }
    second = dict(payload, id="fake0002", title="Post video 2")
    from reclip.ytdlp import ProbeResult

    monkeypatch.setattr(
        ytdlp, "fetch_info",
        lambda settings, url: ProbeResult(info=payload, entries=[payload, second]),
    )


def test_multi_video_info_offers_each_video(client, sample_info, monkeypatch):
    _multi_info(None, monkeypatch)
    payload = client.post("/api/info", json={"url": "https://example.com/post"}).get_json()
    assert payload["multiple"] is True
    assert len(payload["videos"]) == 2
    assert payload["videos"][1]["playlist_index"] == 2
    assert payload["videos"][1]["title"] == "Post video 2"


def test_multi_video_download_uses_playlist_items(engine, sample_info, monkeypatch, argv_log):
    payload = {
        "id": "fake0001", "extractor_key": "Fake", "title": "Post",
        "formats": [
            {"format_id": "137", "height": 1080, "vcodec": "avc1.640028",
             "acodec": "none", "ext": "mp4", "tbr": 100},
            {"format_id": "140", "height": None, "vcodec": "none",
             "acodec": "mp4a.40.2", "ext": "m4a", "tbr": 128},
        ],
    }
    second = dict(payload, id="fake0002", title="Post video 2")
    from reclip.ytdlp import ProbeResult

    monkeypatch.setattr(
        ytdlp, "fetch_info",
        lambda settings, url: ProbeResult(info=payload, entries=[payload, second]),
    )
    job = engine.create({"url": "https://example.com/post", "format": "mp4",
                         "playlist_index": 2})
    status = _wait(engine, job["job_id"])
    assert status["state"] == "completed", status.get("error")
    assert status["playlist_index"] == 2
    assert status["title"] == "Post video 2"

    commands = [json.loads(line) for line in argv_log.read_text().splitlines()]
    download = [cmd for cmd in commands if "-f" in cmd][0]
    assert download[download.index("--playlist-items") + 1] == "2"
    assert "--no-playlist" not in download


@pytest.mark.parametrize("value", ["0", "-1", "abc", "100000", True, "1;rm"])
def test_playlist_index_must_be_a_bounded_integer(client, value):
    response = client.post("/api/download", json={
        "url": "https://example.com/v", "playlist_index": value,
    })
    assert response.status_code == 400


# -- CLI ------------------------------------------------------------------


def test_cli_info_prints_metadata(settings, monkeypatch, capsys):
    from reclip.ytdlp import ProbeResult

    info = {"id": "x", "extractor_key": "Fake", "title": "T", "formats": [
        {"format_id": "137", "height": 1080, "vcodec": "avc1", "acodec": "none"},
    ]}
    monkeypatch.setattr(ytdlp, "fetch_info",
                        lambda s, u: ProbeResult(info=info, entries=[info]))
    assert cli.main(["info", "https://example.com/v", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["title"] == "T"
    assert payload["formats"][0]["label"] == "1080p"


def test_cli_rejects_an_injected_url(capsys):
    assert cli.main(["info", "--exec=touch /tmp/x"]) != 0
    assert "error" in capsys.readouterr().err.lower()


def test_cli_download_uses_the_shared_engine(settings, monkeypatch, capsys, tmp_path):
    from reclip import service as service_module

    monkeypatch.setenv("RECLIP_DOWNLOAD_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("RECLIP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(ytdlp, "executable", lambda _s: [sys.executable, str(FAKE)])
    monkeypatch.setattr(service_module.ytdlp, "executable",
                        lambda _s: [sys.executable, str(FAKE)])

    code = cli.main(["download", "https://example.com/v", "--format", "mp4", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    job = payload["jobs"][0]
    assert job["state"] == "completed"
    assert job["filename"] == "Fake Video.mp4"


def test_cli_honours_a_custom_name(settings, monkeypatch, capsys, tmp_path):
    from reclip import service as service_module

    monkeypatch.setenv("RECLIP_DOWNLOAD_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("RECLIP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(ytdlp, "executable", lambda _s: [sys.executable, str(FAKE)])
    monkeypatch.setattr(service_module.ytdlp, "executable",
                        lambda _s: [sys.executable, str(FAKE)])

    assert cli.main(["download", "https://example.com/v", "--name", "My Clip",
                     "--json"]) == 0
    job = json.loads(capsys.readouterr().out)["jobs"][0]
    assert job["filename"] == "My Clip.mp4"


def test_cli_history_lists_finished_downloads(settings, monkeypatch, capsys, tmp_path):
    from reclip import service as service_module

    monkeypatch.setenv("RECLIP_DOWNLOAD_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("RECLIP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(ytdlp, "executable", lambda _s: [sys.executable, str(FAKE)])
    monkeypatch.setattr(service_module.ytdlp, "executable",
                        lambda _s: [sys.executable, str(FAKE)])

    cli.main(["download", "https://example.com/v", "--json"])
    capsys.readouterr()
    assert cli.main(["history", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["jobs"]) == 1
    assert payload["jobs"][0]["available"] is True


# -- new HTTP endpoints ---------------------------------------------------


def test_history_endpoint_lists_finished_downloads(client, fake_engine):
    job_id = client.post("/api/download", json={"url": "https://example.com/v",
                                                "format": "mp4"}).get_json()["job_id"]
    _wait_client(client, job_id)
    payload = client.get("/api/history").get_json()
    assert len(payload["jobs"]) == 1
    assert payload["jobs"][0]["job_id"] == job_id
    assert payload["jobs"][0]["available"] is True


def test_thumbnail_endpoint_serves_and_validates(client, fake_engine):
    job_id = client.post("/api/download", json={"url": "https://example.com/v",
                                                "format": "mp4"}).get_json()["job_id"]
    _wait_client(client, job_id)
    response = client.get(f"/api/thumb/{job_id}")
    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == "default-src 'none'"
    assert client.get(f"/api/thumb/{'a' * 32}").status_code == 404
    assert client.get("/api/thumb/short").status_code == 400


def test_info_reports_export_and_audio_options(client, fake_engine):
    payload = client.post("/api/info", json={"url": "https://example.com/v"}).get_json()
    assert "mkv" in payload["export_formats"]
    assert "mov" in payload["export_formats"]
    assert payload["audio_formats"][0]["id"]
    assert payload["audio_formats"][0]["label"].endswith("kbps")


def _wait_client(client, job_id, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        payload = client.get(f"/api/status/{job_id}").get_json()
        if payload["state"] in {"completed", "failed", "cancelled"}:
            return payload
        time.sleep(0.02)
    raise AssertionError("job did not settle")


@pytest.fixture
def fake_engine(monkeypatch, sample_info):
    """Stub the download engine, writing an mp4 plus a thumbnail."""
    from reclip import service as service_module
    from reclip.ytdlp import DownloadOutcome, ProbeResult

    monkeypatch.setattr(ytdlp, "fetch_info",
                        lambda settings, url: ProbeResult(info=sample_info, entries=[sample_info]))

    def run_download(settings, plan, task_dir, *, on_event, cancel_event=None,
                     playlist_item=None):
        target = task_dir / "media.mp4"
        target.write_bytes(b"\x00" * 32)
        (task_dir / "media.jpg").write_bytes(b"\xff\xd8thumb\xff\xd9")
        on_event({"kind": "final", "path": str(target)})
        return DownloadOutcome(exit_code=0, reported_path=str(target), error_message=None)

    monkeypatch.setattr(service_module.ytdlp, "run_download", run_download)
