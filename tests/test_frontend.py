"""Frontend regression tests: browser downloads are server-side by default.

The page must never push a file into the browser's download folder on its own
unless the server was started with ``RECLIP_AUTO_BROWSER_DOWNLOAD=1``. The
static tests below pin the rendered markup (the flag, the gated auto-save, the
manual Save button, history rendering that never saves); when Node.js is
available the page's inline script is additionally executed in a DOM stub
(``frontend/browser_download_harness.mjs``) to prove the behaviour.
"""

import dataclasses
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from reclip.config import ConfigError, load_settings

HARNESS = Path(__file__).resolve().parent / "frontend" / "browser_download_harness.mjs"
NODE = shutil.which("node")


def _page(client, tmp_path, name="index.html"):
    response = client.get("/")
    assert response.status_code == 200
    path = tmp_path / name
    path.write_bytes(response.data)
    return path, response.get_data(as_text=True)


def test_auto_browser_download_defaults_to_off(client, tmp_path):
    _path, html = _page(client, tmp_path)
    assert "const AUTO_BROWSER_DOWNLOAD = false;" in html


def test_auto_browser_download_renders_true_when_enabled(settings, store, service, tmp_path):
    from reclip.web import create_app

    enabled = dataclasses.replace(settings, auto_browser_download=True)
    app = create_app(enabled, service=service, store=store, start_sweeper=False)
    with app.test_client() as c:
        _path, html = _page(c, tmp_path, "index-on.html")
    assert "const AUTO_BROWSER_DOWNLOAD = true;" in html


def test_completion_auto_save_is_gated_by_the_flag(client, tmp_path):
    _path, html = _page(client, tmp_path)
    assert "if (AUTO_BROWSER_DOWNLOAD) saveCard(idx);" in html
    # saveCard is referenced exactly three times: its definition, the manual
    # click dispatch and the gated auto-save — no other call site may exist.
    assert len(re.findall(r"saveCard\s*\(", html)) == 3


def test_manual_save_button_is_preserved(client, tmp_path):
    _path, html = _page(client, tmp_path)
    assert 'data-action="save"' in html


def test_history_rendering_never_saves(client, tmp_path):
    _path, html = _page(client, tmp_path)
    # Everything between the history section marker and the boot calls is
    # loadHistory()/renderHistory(); none of it may trigger a download.
    section = html.split("// -- history", 1)[1].split("initTheme();", 1)[0]
    assert "saveCard" not in section
    # History entries are plain links with a refresh action only.
    assert 'data-history-action="refresh"' in html


# -- the setting itself ----------------------------------------------------


def test_auto_browser_download_defaults_to_false(monkeypatch):
    monkeypatch.delenv("RECLIP_AUTO_BROWSER_DOWNLOAD", raising=False)
    assert load_settings().auto_browser_download is False


@pytest.mark.parametrize("raw,expected", [
    ("1", True), ("true", True), ("yes", True), ("on", True),
    ("0", False), ("false", False), ("no", False), ("off", False),
])
def test_auto_browser_download_parses_booleans(monkeypatch, raw, expected):
    monkeypatch.setenv("RECLIP_AUTO_BROWSER_DOWNLOAD", raw)
    assert load_settings().auto_browser_download is expected


def test_auto_browser_download_rejects_garbage(monkeypatch):
    monkeypatch.setenv("RECLIP_AUTO_BROWSER_DOWNLOAD", "maybe")
    with pytest.raises(ConfigError):
        load_settings()


# -- behavioural test: run the page script in Node with a DOM stub ---------


@pytest.mark.skipif(NODE is None, reason="node.js is not available")
@pytest.mark.parametrize("enabled,expected_auto", [(False, 0), (True, 1)])
def test_page_script_auto_downloads_only_when_enabled(
    settings, store, service, tmp_path, enabled, expected_auto
):
    from reclip.web import create_app

    page_settings = dataclasses.replace(settings, auto_browser_download=enabled)
    app = create_app(page_settings, service=service, store=store, start_sweeper=False)
    with app.test_client() as c:
        page, _html = _page(c, tmp_path, f"index-{enabled}.html")

    proc = subprocess.run(
        [NODE, str(HARNESS), str(page), str(expected_auto)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
