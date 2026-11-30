"""The one place ReClip builds a yt-dlp command line, and the only place it
starts one.

Two properties are guaranteed here and nowhere else:

* the URL is always the final argv element, preceded by ``--``, and it has
  already been checked to be an http(s) URL without control characters, so a
  caller cannot smuggle a yt-dlp option in through it;
* every other value that reaches an option value is validated against an
  allowlist first (format ids, playlist indexes, output paths are server-built).

``--ignore-config`` is always present so that a ``yt-dlp.conf`` dropped next to
the process cannot inject options either.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import plan as plan_module
from . import progress as progress_module
from .errors import ExtractionFailed, InvalidRequest, ReclipError, Unavailable
from .process import Deadlines, ProcessCancelled, ProcessStopError, ProcessTimeout, run_streaming

MAX_URL_LENGTH = 2048
_ILLEGAL_URL_CHARS = set(" \t\r\n\x00\\")


@dataclass
class ProbeResult:
    """Metadata for one media resource."""

    info: dict
    entries: list[dict]

    @property
    def is_multi(self) -> bool:
        return len(self.entries) > 1


def validate_url(url):
    """Return *url* unchanged when it is a plain http(s) URL, else raise.

    Rejecting anything that does not start with a scheme also rejects strings
    starting with ``-``, which yt-dlp would otherwise parse as an option.
    """
    if not isinstance(url, str):
        raise InvalidRequest("URL must be a string")
    candidate = url.strip()
    if not candidate:
        raise InvalidRequest("No URL provided")
    if len(candidate) > MAX_URL_LENGTH:
        raise InvalidRequest("URL is too long")
    if _ILLEGAL_URL_CHARS & set(candidate):
        raise InvalidRequest("URL contains illegal characters")
    try:
        parts = urlsplit(candidate)
    except ValueError:
        raise InvalidRequest("Invalid URL") from None
    if parts.scheme not in {"http", "https"}:
        raise InvalidRequest("Only http and https URLs are supported")
    if not parts.netloc:
        raise InvalidRequest("Invalid URL")
    if parts.username is not None and (parts.hostname is None or not parts.hostname):
        raise InvalidRequest("Invalid URL")
    return candidate


def executable(settings):
    """Resolve the yt-dlp entry point for this interpreter.

    Running it as a module of the *same* interpreter keeps ``requirements.txt``
    authoritative: a container entrypoint that upgrades yt-dlp into the running
    user's site-packages takes effect without PATH guessing.
    """
    if settings.ytdlp_bin:
        return [settings.ytdlp_bin]
    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    found = shutil.which("yt-dlp")
    if found:
        return [found]
    raise Unavailable("yt-dlp is not installed", code="ytdlp_missing")


def base_args(settings):
    """Deployment-level options, taken from configuration only."""
    args = ["--ignore-config", "--color", "never"]
    if settings.cookies_file is not None:
        args.extend(["--cookies", str(settings.cookies_file)])
    if settings.proxy:
        args.extend(["--proxy", settings.proxy])
    if settings.user_agent:
        args.extend(["--user-agent", settings.user_agent])
    args.extend([
        "--socket-timeout", f"{settings.socket_timeout:g}",
        "--extractor-retries", str(settings.extractor_retries),
        "--retries", str(settings.http_retries),
        "--fragment-retries", str(settings.fragment_retries),
        "--concurrent-fragments", str(settings.concurrent_fragments),
    ])
    args.extend(settings.extra_ytdlp_args)
    return args


def _tail(settings, url, *, playlist_item=None):
    if playlist_item is None:
        args = ["--no-playlist"]
    else:
        args = ["--playlist-items", str(playlist_item)]
    args.extend(["--", url])
    return args


def probe_command(settings, url):
    """Command that prints metadata only."""
    return [
        *executable(settings),
        *base_args(settings),
        "--no-playlist",
        "--no-progress",
        "--dump-single-json",
        "--",
        validate_url(url),
    ]


def playlist_command(settings, url):
    """Command that expands a playlist into its entries."""
    return [
        *executable(settings),
        *base_args(settings),
        "--flat-playlist",
        "--no-progress",
        "--dump-single-json",
        "--",
        validate_url(url),
    ]


def download_command(settings, resolved_plan, task_dir, *, playlist_item=None):
    """Build the download argv for a resolved plan."""
    selector = plan_module.selector_for_command(resolved_plan)
    source_url = validate_url(resolved_plan.get("source_url"))
    task_dir = Path(task_dir).resolve()
    task_dir.mkdir(parents=True, exist_ok=True)

    command = [
        *executable(settings),
        *base_args(settings),
        "--continue",
        "--part",
        "--newline",
        "--progress",
        "--progress-delta", f"{settings.progress_interval:g}",
        "--progress-template",
        "download:RECLIP_PROGRESS "
        "%(progress.{status,downloaded_bytes,total_bytes,total_bytes_estimate,"
        "speed,eta,fragment_index,fragment_count})j",
        "--progress-template",
        "postprocess:RECLIP_POSTPROCESS %(progress.{status,postprocessor})j",
        "--print",
        "after_move:RECLIP_FINAL %(filepath)j",
        "--no-simulate",
        "--abort-on-unavailable-fragments",
        "--no-mtime",
        "-f", selector,
        "-o", str(task_dir / "media.%(ext)s"),
    ]

    choice = resolved_plan.get("kind")
    export = resolved_plan.get("export_format")
    if choice == "audio":
        command.extend(["-x", "--audio-format", export])
    elif choice == "video":
        # Merge straight into the requested container and remux single-stream
        # sources, which changes the container only — no generational loss.
        command.extend(["--merge-output-format", export, "--remux-video", export])
    else:
        raise ReclipError("Invalid format choice", code="invalid_format")

    if settings.write_thumbnails:
        # Saving the thumbnail next to the media is what lets history previews
        # survive after the site's CDN URL expires, without ReClip fetching any
        # user-supplied URL itself.
        command.extend(["--write-thumbnail", "--convert-thumbnails", "jpg"])

    command.extend(_tail(settings, source_url, playlist_item=playlist_item))
    return command


def _split_objects(stdout):
    """Parse every JSON object in ``stdout``, skipping unparsable lines."""
    objects = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            objects.append(value)
    return objects


def _run_capture(settings, command, deadline_seconds, *, label):
    lines = []
    errors = []
    finished = {}

    def on_line(line):
        error = progress_module.error_lines(line)
        if error:
            errors.append(error)
        if line.startswith("{"):
            lines.append(line)
        if progress_module.parse_line(line) is not None:
            finished["progress"] = True

    deadlines = Deadlines(
        prepare=deadline_seconds,
        idle=deadline_seconds,
        process=deadline_seconds,
        attempt=deadline_seconds,
    )
    try:
        code = run_streaming(command, on_line, deadlines=deadlines, label=label)
    except ProcessTimeout:
        raise ExtractionFailed(f"{label} timed out", code=f"{label}_timeout") from None
    except ProcessStopError as exc:
        raise ExtractionFailed(str(exc), code="process_error") from None

    if code != 0:
        message = progress_module.summarize_error(
            errors, fallback=f"{label} failed with exit code {code}"
        )
        raise ExtractionFailed(message, code=f"{label}_failed")
    return lines


def parse_info_objects(settings, url, lines):
    """Turn dumped JSON lines into a :class:`ProbeResult`."""
    objects = _split_objects("\n".join(lines))
    if not objects:
        raise ExtractionFailed("yt-dlp returned no metadata", code="empty_metadata")
    entries = objects
    info = objects[0]
    return ProbeResult(info=info, entries=entries)


def fetch_info(settings, url):
    """Fetch metadata for one media resource.

    Multi-video posts (X/Twitter, Reddit galleries) emit one object per video
    even with ``--no-playlist``; all of them are returned so the caller can
    offer each video instead of silently keeping the first.
    """
    url = validate_url(url)
    command = probe_command(settings, url)
    lines = _run_capture(settings, command, settings.probe_timeout, label="info")
    return parse_info_objects(settings, url, lines)


def fetch_playlist(settings, url):
    """Expand a playlist URL into entry URLs."""
    url = validate_url(url)
    command = playlist_command(settings, url)
    lines = _run_capture(settings, command, settings.playlist_timeout, label="playlist")
    objects = _split_objects("\n".join(lines))
    if not objects:
        raise ExtractionFailed("Playlist returned no entries", code="empty_playlist")
    payload = objects[0]
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        raise ExtractionFailed("URL is not a playlist", code="not_a_playlist")

    urls = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        candidate = entry.get("url") or entry.get("webpage_url")
        if isinstance(candidate, str) and candidate:
            urls.append(candidate)
    if not urls:
        raise ExtractionFailed("Playlist returned no entries", code="empty_playlist")
    return urls


@dataclass
class DownloadOutcome:
    """What a download attempt produced."""

    exit_code: int
    reported_path: str | None
    error_message: str | None


def run_download(settings, resolved_plan, task_dir, *, on_event, cancel_event=None, playlist_item=None):
    """Execute one download attempt, streaming structured events to *on_event*."""
    command = download_command(settings, resolved_plan, task_dir, playlist_item=playlist_item)
    errors = []
    outcome = {"path": None}

    deadlines = Deadlines(
        prepare=settings.prepare_timeout,
        idle=settings.idle_timeout,
        process=settings.process_timeout,
        attempt=settings.attempt_timeout,
    )

    def on_line(line):
        event = progress_module.parse_line(line)
        if event is not None:
            # Advance the phase budgets, or a long but healthy download would
            # still be judged against the (short) preparation deadline.
            deadlines.observe(event)
            if event["kind"] == "final":
                outcome["path"] = event["path"]
            on_event(event)
            return
        message = progress_module.error_lines(line)
        if message:
            errors.append(message)

    try:
        exit_code = run_streaming(
            command, on_line, deadlines=deadlines, cancel_event=cancel_event, label="download"
        )
    except ProcessCancelled as exc:
        raise
    except ProcessTimeout as exc:
        raise ReclipError(
            _timeout_message(exc.reason), code=exc.reason
        ) from None
    except ProcessStopError as exc:
        raise ReclipError(str(exc), code="process_error") from None

    message = None
    if exit_code != 0:
        message = progress_module.summarize_error(
            errors, fallback=f"yt-dlp exited with code {exit_code}"
        )
    return DownloadOutcome(
        exit_code=exit_code,
        reported_path=outcome["path"],
        error_message=message,
    )


_TIMEOUT_MESSAGES = {
    "prepare_timeout": "Timed out while preparing the download",
    "idle_timeout": "Download stalled and was stopped",
    "process_timeout": "Timed out while processing the media",
    "attempt_timeout": "Download exceeded the maximum attempt time",
}


def _timeout_message(reason):
    return _TIMEOUT_MESSAGES.get(reason, "Download timed out")


def ffmpeg_available():
    return shutil.which("ffmpeg") is not None
