"""Filename sanitising.

Regression for upstream #89: a title containing a line break made
``Content-Disposition`` invalid, so ``/api/file`` returned 500 *after* a
successful download.
"""

import pytest

from reclip import filenames

JOB_ID = "0123456789abcdef0123456789abcdef"


def test_line_breaks_are_collapsed():
    name = filenames.build_filename("Hello\nWorld\r\nAgain", JOB_ID, ".mp4")
    assert "\n" not in name and "\r" not in name
    assert name == "Hello World Again.mp4"


def test_control_characters_are_removed():
    name = filenames.build_filename("Bad\x00Name\x07", JOB_ID, ".mp4")
    assert name == "BadName.mp4"


def test_path_separators_are_replaced():
    name = filenames.build_filename("../../etc/passwd", JOB_ID, ".mp4")
    assert "/" not in name and "\\" not in name
    assert not name.startswith(".")


def test_reserved_windows_names_are_prefixed():
    name = filenames.build_filename("CON", JOB_ID, ".mp4")
    assert name.split(".")[0].upper() != "CON"


def test_trailing_dots_and_spaces_are_stripped():
    name = filenames.build_filename("  trailing.  ", JOB_ID, ".mp4")
    assert name == "trailing.mp4"


def test_title_longer_than_the_limit_is_truncated():
    name = filenames.build_filename("a" * 400, JOB_ID, ".mp4")
    stem = name[: -len(".mp4")]
    assert len(stem) <= 100


def test_multibyte_titles_stay_within_the_byte_budget():
    name = filenames.build_filename("é" * 400, JOB_ID, ".mp4")
    assert len(name.encode("utf-8")) <= 180


def test_duplicate_extension_is_not_doubled():
    name = filenames.build_filename("clip.mp4", JOB_ID, ".mp4")
    assert name == "clip.mp4"


def test_empty_title_falls_back_to_the_job_id():
    name = filenames.build_filename("", JOB_ID, ".mp4")
    assert name == f"download-{JOB_ID[:8]}.mp4"


def test_title_of_only_punctuation_falls_back():
    name = filenames.build_filename("!!!", JOB_ID, ".mp3")
    assert name == f"download-{JOB_ID[:8]}.mp3"


def test_emoji_and_cjk_titles_are_kept():
    name = filenames.build_filename("视频 🎬 clip", JOB_ID, ".mp4")
    assert "视频" in name and name.endswith(".mp4")


@pytest.mark.parametrize("extension", [".exe", ".sh", ".php", "", ".part"])
def test_non_media_extensions_are_rejected(extension):
    with pytest.raises(filenames.InvalidFilename):
        filenames.build_filename("title", JOB_ID, extension)


def test_invalid_job_id_is_rejected():
    with pytest.raises(filenames.InvalidFilename):
        filenames.build_filename("title", "not-a-job", ".mp4")


def test_extension_of_stored_path():
    assert filenames.extension_of("abc.mp4") == ".mp4"
    assert filenames.extension_of("abc.MKV") == ".mkv"
    assert filenames.extension_of("") == ""
