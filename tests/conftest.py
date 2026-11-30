import dataclasses
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from reclip.config import load_settings  # noqa: E402
from reclip.service import JobService  # noqa: E402
from reclip.store import JobStore  # noqa: E402


@pytest.fixture
def settings(tmp_path):
    """Settings pointed at throwaway directories."""
    base = load_settings()
    return dataclasses.replace(
        base,
        download_dir=tmp_path / "downloads",
        data_dir=tmp_path / "data",
        ytdlp_bin=None,
    )


@pytest.fixture
def store(settings):
    settings.ensure_directories()
    instance = JobStore(settings.db_path)
    instance.initialize()
    return instance


@pytest.fixture
def service(settings, store):
    return JobService(settings, store)


@pytest.fixture
def client(settings, store, service):
    from reclip.web import create_app

    app = create_app(settings, service=service, store=store)
    app.config.update(TESTING=True)
    with app.test_client() as test_client:
        yield test_client


@pytest.fixture
def sample_info():
    """A small metadata payload resembling a YouTube result."""
    return {
        "id": "abc123",
        "extractor_key": "Youtube",
        "title": "Sample",
        "formats": [
            {"format_id": "137", "height": 1080, "vcodec": "avc1.640028", "acodec": "none",
             "ext": "mp4", "tbr": 4000, "protocol": "https"},
            {"format_id": "248", "height": 1080, "vcodec": "vp9", "acodec": "none",
             "ext": "webm", "tbr": 5000, "protocol": "https"},
            {"format_id": "140", "height": None, "vcodec": "none", "acodec": "mp4a.40.2",
             "ext": "m4a", "tbr": 128, "protocol": "https"},
            {"format_id": "251", "height": None, "vcodec": "none", "acodec": "opus",
             "ext": "webm", "tbr": 160, "protocol": "https"},
            {"format_id": "18", "height": 360, "vcodec": "avc1.42001E", "acodec": "mp4a.40.2",
             "ext": "mp4", "tbr": 500, "protocol": "https"},
        ],
    }
