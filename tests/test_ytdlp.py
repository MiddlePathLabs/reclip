"""Every yt-dlp invocation must be immune to argument injection.

The exploit these tests pin down: a URL of ``--exec=...`` was passed straight
to yt-dlp, which parsed it as an option rather than a URL.
"""

import pytest

from reclip import plan, ytdlp
from reclip.errors import InvalidRequest
from reclip.plan import PlanError


@pytest.mark.parametrize("url", [
    "--exec=touch /tmp/pwned",
    "-U",
    "--batch-file=/etc/passwd",
    "--config-location=/tmp/evil.conf",
    "-o/tmp/x",
])
def test_option_like_urls_are_rejected(url):
    with pytest.raises(InvalidRequest):
        ytdlp.validate_url(url)


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ftp://example.com/x",
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "//example.com/x",
    "http://",
    "",
    "   ",
])
def test_non_http_urls_are_rejected(url):
    with pytest.raises(InvalidRequest):
        ytdlp.validate_url(url)


def test_control_characters_in_url_are_rejected():
    with pytest.raises(InvalidRequest):
        ytdlp.validate_url("https://example.com/a\nb")


def test_long_url_is_rejected():
    with pytest.raises(InvalidRequest):
        ytdlp.validate_url("https://example.com/" + "a" * 4000)


def test_http_url_is_accepted():
    assert ytdlp.validate_url("https://example.com/watch?v=1") == "https://example.com/watch?v=1"


def test_probe_command_terminates_options_with_double_dash(settings):
    command = ytdlp.probe_command(settings, "https://example.com/v")
    assert command[-2:] == ["--", "https://example.com/v"]


def test_playlist_command_terminates_options_with_double_dash(settings):
    command = ytdlp.playlist_command(settings, "https://example.com/p")
    assert command[-2:] == ["--", "https://example.com/p"]


def test_download_command_puts_url_last_after_terminator(settings, sample_info, tmp_path):
    resolved = plan.resolve_plan(
        "https://example.com/v", "video", None, info=sample_info
    )
    command = ytdlp.download_command(settings, resolved, tmp_path)
    assert command[-2:] == ["--", "https://example.com/v"]


def test_commands_ignore_user_config(settings):
    for command in (
        ytdlp.probe_command(settings, "https://example.com/v"),
        ytdlp.playlist_command(settings, "https://example.com/p"),
    ):
        assert "--ignore-config" in command


def test_download_command_ignores_user_config(settings, sample_info, tmp_path):
    resolved = plan.resolve_plan("https://example.com/v", "audio", None, info=sample_info)
    assert "--ignore-config" in ytdlp.download_command(settings, resolved, tmp_path)


@pytest.mark.parametrize("bad", [
    "--exec=1", "137; rm -rf /", "137+251", "../137", "", "a b", "a/b",
])
def test_format_ids_must_be_allowlisted(bad):
    with pytest.raises(PlanError):
        plan.validate_format_id(bad)


def test_stored_selector_is_revalidated(settings, sample_info, tmp_path):
    resolved = plan.resolve_plan("https://example.com/v", "video", None, info=sample_info)
    resolved["format_selector"] = "137 --exec=x"
    with pytest.raises(PlanError):
        ytdlp.download_command(settings, resolved, tmp_path)


def test_playlist_item_variant_keeps_options_before_positional(settings, sample_info, tmp_path):
    resolved = plan.resolve_plan(
        "https://example.com/post", "video", None, info=sample_info, playlist_index=2
    )
    command = ytdlp.download_command(settings, resolved, tmp_path, playlist_item=2)
    assert command[-4:] == ["--playlist-items", "2", "--", "https://example.com/post"]
    assert "--no-playlist" not in command


def test_download_command_is_a_list_of_strings(settings, sample_info, tmp_path):
    resolved = plan.resolve_plan("https://example.com/v", "video", None, info=sample_info)
    command = ytdlp.download_command(settings, resolved, tmp_path)
    assert all(isinstance(part, str) for part in command)
