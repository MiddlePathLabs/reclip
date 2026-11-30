"""Format resolution: pinned selectors and codec preference."""

import pytest

from reclip import plan
from reclip.plan import PlanError


def test_video_plan_prefers_h264_and_pairs_aac(sample_info):
    resolved = plan.resolve_plan("https://example.com/v", "video", None, info=sample_info)
    # 1080p VP9 has a higher bitrate, but H.264 plays everywhere.
    assert resolved["format_selector"] == "137+140"
    assert resolved["streams"][0]["id"] == "137"
    assert resolved["streams"][1]["id"] == "140"


def test_requested_format_id_is_honoured(sample_info):
    resolved = plan.resolve_plan("https://example.com/v", "video", "248", info=sample_info)
    assert resolved["streams"][0]["id"] == "248"
    assert resolved["streams"][1]["id"] == "140"


def test_unavailable_requested_format_is_rejected(sample_info):
    with pytest.raises(PlanError):
        plan.resolve_plan("https://example.com/v", "video", "999", info=sample_info)


def test_audio_plan_picks_an_audio_only_stream(sample_info):
    resolved = plan.resolve_plan("https://example.com/v", "audio", None, info=sample_info)
    assert resolved["format_selector"] in {"140", "251"}
    assert len(resolved["streams"]) == 1


def test_progressive_stream_needs_no_second_stream(sample_info):
    formats = [item for item in sample_info["formats"] if item["format_id"] == "18"]
    info = dict(sample_info, formats=formats)
    resolved = plan.resolve_plan("https://example.com/v", "video", None, info=info)
    assert resolved["format_selector"] == "18"
    assert len(resolved["streams"]) == 1


def test_unknown_codec_counts_as_compatible():
    assert plan.plays_everywhere({"vcodec": ""}) is True
    assert plan.plays_everywhere({"vcodec": "avc1.640028"}) is True
    assert plan.plays_everywhere({"vcodec": "vp9"}) is False
    assert plan.plays_everywhere({"vcodec": "av01.0.08M"}) is False


def test_quality_options_offer_each_codec_at_a_height(sample_info):
    options = plan.quality_options(sample_info)
    # 1080p is offered twice (H.264 and VP9) so a codec can be chosen
    # explicitly, but H.264 comes first because it plays everywhere.
    heights = [item["height"] for item in options]
    assert heights == [1080, 1080, 360]
    assert options[0]["id"] == "137"
    assert options[0]["compatible"] is True
    assert options[0]["label"] == "1080p"
    assert options[1]["id"] == "248"
    assert options[1]["compatible"] is False
    assert options[1]["label"] == "1080p vp9"


def test_quality_options_flag_incompatible_codecs():
    info = {
        "formats": [
            {"format_id": "399", "height": 1080, "vcodec": "av01.0.08M", "acodec": "none"},
        ]
    }
    options = plan.quality_options(info)
    assert options[0]["compatible"] is False
    assert options[0]["label"] == "1080p av1"


def test_quality_options_ignore_audio_and_storyboards(sample_info):
    options = plan.quality_options(sample_info)
    ids = {item["id"] for item in options}
    assert "140" not in ids and "251" not in ids


def test_plan_records_playlist_index_in_identity(sample_info):
    resolved = plan.resolve_plan(
        "https://example.com/post", "video", None, info=sample_info, playlist_index=3
    )
    assert resolved["playlist_index"] == 3
    assert resolved["video_id"] == "abc123#3"


def test_resume_accepts_an_unchanged_plan(sample_info):
    first = plan.resolve_plan("https://example.com/v", "video", None, info=sample_info)
    second = plan.resolve_plan("https://example.com/v", "video", None, info=sample_info)
    plan.validate_resume(first, second)


def test_resume_rejects_a_changed_selector(sample_info):
    first = plan.resolve_plan("https://example.com/v", "video", None, info=sample_info)
    second = plan.resolve_plan("https://example.com/v", "video", "248", info=sample_info)
    with pytest.raises(PlanError):
        plan.validate_resume(first, second)


def test_resume_rejects_a_changed_format_choice(sample_info):
    first = plan.resolve_plan("https://example.com/v", "video", None, info=sample_info)
    second = plan.resolve_plan("https://example.com/v", "audio", None, info=sample_info)
    with pytest.raises(PlanError):
        plan.validate_resume(first, second)


def test_resume_ignores_url_text_and_uses_resource_identity(sample_info):
    first = plan.resolve_plan("https://example.com/v", "video", None, info=sample_info)
    second = plan.resolve_plan("https://example.com/other", "video", None, info=sample_info)
    plan.validate_resume(first, second)  # identity is extractor+video id, not the URL text


def test_plan_rejects_unknown_format_choice(sample_info):
    with pytest.raises(PlanError):
        plan.resolve_plan("https://example.com/v", "gif", None, info=sample_info)


def test_plan_rejects_missing_formats():
    with pytest.raises(PlanError):
        plan.resolve_plan("https://example.com/v", "video", None, info={"formats": []})
