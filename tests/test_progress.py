"""Structured progress parsing and normalisation."""

import json

from reclip import progress


def _line(kind, payload):
    prefix = progress.DOWNLOAD_PREFIX if kind == "download" else progress.POSTPROCESS_PREFIX
    return prefix + json.dumps(payload)


def test_download_line_is_parsed():
    event = progress.parse_line(_line("download", {"status": "downloading", "downloaded_bytes": 5}))
    assert event["kind"] == "download"
    assert event["data"]["downloaded_bytes"] == 5


def test_postprocess_line_is_parsed():
    event = progress.parse_line(_line("postprocess", {"status": "started", "postprocessor": "Merger"}))
    assert event["kind"] == "postprocess"


def test_final_line_returns_the_path():
    event = progress.parse_line(progress.FINAL_PREFIX + json.dumps("/tmp/media.mp4"))
    assert event == {"kind": "final", "path": "/tmp/media.mp4"}


def test_unrelated_output_is_ignored():
    assert progress.parse_line("[download]  42.3% of 1.00MiB") is None
    assert progress.parse_line("") is None
    assert progress.parse_line(None) is None


def test_malformed_payloads_are_ignored():
    assert progress.parse_line(progress.DOWNLOAD_PREFIX + "{not json") is None
    assert progress.parse_line(progress.DOWNLOAD_PREFIX + "[1,2]") is None
    assert progress.parse_line(progress.FINAL_PREFIX + "null") is None


def test_oversized_line_is_ignored():
    huge = progress.DOWNLOAD_PREFIX + json.dumps({"status": "x" * 40000})
    assert progress.parse_line(huge) is None


def test_percent_uses_total_bytes():
    value = progress.normalize_download({"downloaded_bytes": 50, "total_bytes": 200}, now=1.0)
    assert value["percent"] == 25.0
    assert value["total_is_estimate"] is False


def test_percent_falls_back_to_estimate():
    value = progress.normalize_download(
        {"downloaded_bytes": 50, "total_bytes": None, "total_bytes_estimate": 100}, now=1.0
    )
    assert value["percent"] == 50.0
    assert value["total_is_estimate"] is True


def test_percent_is_none_without_a_total():
    value = progress.normalize_download({"downloaded_bytes": 50}, now=1.0)
    assert value["percent"] is None


def test_percent_is_clamped():
    value = progress.normalize_download({"downloaded_bytes": 500, "total_bytes": 100}, now=1.0)
    assert value["percent"] == 100.0


def test_negative_and_non_finite_values_are_dropped():
    value = progress.normalize_download(
        {"downloaded_bytes": -1, "total_bytes": 100, "speed": "fast", "eta": float("inf")},
        now=1.0,
    )
    assert value["downloaded_bytes"] is None
    assert value["speed_bps"] is None
    assert value["eta_seconds"] is None


def test_booleans_are_not_accepted_as_numbers():
    value = progress.normalize_download({"downloaded_bytes": True, "total_bytes": 10}, now=1.0)
    assert value["downloaded_bytes"] is None


def test_postprocess_normalisation():
    value = progress.normalize_postprocess({"status": "started", "postprocessor": "Merger"}, now=2.0)
    assert value["stage"] == "Merger"
    assert value["scope"] == "postprocess"


def test_error_lines_are_extracted():
    assert progress.error_lines("ERROR: Video unavailable") == "Video unavailable"
    assert progress.error_lines("WARNING: something") is None
    assert progress.error_lines("ERROR:   ") is None


def test_summarize_error_prefers_the_last_message():
    assert progress.summarize_error(["first", "second"], fallback="x") == "second"
    assert progress.summarize_error([], fallback="fallback") == "fallback"
