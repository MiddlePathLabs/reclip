#!/usr/bin/env python3
"""Optional transcription for files ReClip has downloaded.

This is deliberately *not* part of the ReClip application: it is not imported by
the web server, it adds no dependency to ``requirements.txt``, and nothing in the
API or UI reaches it. Extract upstream's ASR pipeline (#61) was a 7,700-line
worker service with its own database, so only the capability is kept here, as a
script you run yourself.

Two backends, in order of preference:

1. Subtitles the site already publishes. Uses yt-dlp's own ``--write-subs``, so
   it needs nothing beyond what ReClip already installed, and it is exact.
2. Local speech recognition, if you install one::

       pip install faster-whisper

   Audio is extracted with ffmpeg and transcribed on this machine; nothing is
   uploaded anywhere.

Usage::

    ./transcribe.py https://example.com/video
    ./transcribe.py ~/reclip-downloads/<job_id>.mp4 -o notes.txt
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_TIMESTAMP = re.compile(r"^\d{2}:\d{2}:\d{2}\.\d{3}\s+-->\s+\d{2}:\d{2}:\d{2}\.\d{3}")


def run(command, timeout=600):
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip().splitlines()[-1])
    return result.stdout


def vtt_to_text(path: Path) -> str:
    """Collapse a WebVTT file into plain paragraphs, dropping cue metadata."""
    lines = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line == "WEBVTT" or line.startswith(("NOTE", "Kind:", "Language:")):
            continue
        if _TIMESTAMP.match(line) or line.isdigit():
            continue
        if not lines or lines[-1] != line:
            lines.append(line)
    return "\n".join(lines)


def from_subtitles(source: str, workdir: Path, langs: str) -> str | None:
    """Return published subtitles for *source*, or None when there are none."""
    template = str(workdir / "subs.%(ext)s")
    command = [
        sys.executable, "-m", "yt_dlp",
        "--ignore-config", "--skip-download",
        "--write-subs", "--write-auto-subs",
        "--sub-langs", langs, "--sub-format", "vtt/best",
        "-o", template, "--", source,
    ]
    try:
        run(command)
    except RuntimeError as exc:
        print(f"  (no subtitles: {exc})", file=sys.stderr)
        return None
    files = sorted(workdir.glob("subs*.vtt"))
    if not files:
        return None
    return vtt_to_text(files[0])


def from_speech(media: Path, model_name: str) -> str:
    """Transcribe locally with faster-whisper when it is installed."""
    try:
        from faster_whisper import WhisperModel  # noqa: PLC0415 - optional
    except ImportError:
        raise SystemExit(
            "No subtitles were available and faster-whisper is not installed.\n"
            "Install an ASR backend with:  pip install faster-whisper"
        ) from None

    model = WhisperModel(model_name, device="auto", compute_type="int8")
    segments, _info = model.transcribe(str(media), vad_filter=True)
    return "\n".join(segment.text.strip() for segment in segments if segment.text.strip())


def download_audio(source: str, workdir: Path) -> Path:
    template = str(workdir / "audio.%(ext)s")
    run([
        sys.executable, "-m", "yt_dlp",
        "--ignore-config", "--no-playlist",
        "-x", "--audio-format", "wav",
        "-o", template, "--", source,
    ])
    files = sorted(workdir.glob("audio*.wav"))
    if not files:
        raise SystemExit("yt-dlp produced no audio to transcribe")
    return files[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Transcribe a download (optional add-on).")
    parser.add_argument("source", help="a URL, or a media file already on disk")
    parser.add_argument("-o", "--output", default=None, help="write the text here")
    parser.add_argument("--langs", default="en.*,en", help="subtitle languages to prefer")
    parser.add_argument("--model", default="small", help="faster-whisper model size")
    args = parser.parse_args(argv)

    source_path = Path(args.source).expanduser()
    is_file = source_path.is_file()

    with tempfile.TemporaryDirectory(prefix="reclip-transcribe-") as tmp:
        workdir = Path(tmp)
        text = None

        if not is_file:
            text = from_subtitles(args.source, workdir, args.langs)
            if text is None:
                media = download_audio(args.source, workdir)
                text = from_speech(media, args.model)
        else:
            text = from_speech(source_path, args.model)

        if not text or not text.strip():
            raise SystemExit("Nothing was transcribed")

        if args.output:
            Path(args.output).expanduser().write_text(text + "\n", encoding="utf-8")
            print(f"wrote {args.output}")
        else:
            print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
