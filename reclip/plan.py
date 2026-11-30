"""Resolving a media choice into a pinned, resumable yt-dlp selector.

Resolution happens once, against the metadata the user was shown, and the
resulting plan is stored with the job. A retry therefore re-downloads the same
streams instead of silently following whatever "best" means today, which is
what makes a resumed download trustworthy.
"""

from __future__ import annotations

import re
from typing import Any, Callable

FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MAX_FORMAT_ID_LENGTH = 64

# Containers we can merge into without re-encoding, and the audio containers
# each one accepts.
VIDEO_CONTAINERS = ("mp4", "mkv", "mov")
AUDIO_CODECS = ("mp3", "m4a", "opus", "flac", "wav", "aac")

# Prefer streams that play everywhere: H.264 video, AAC audio. The trailing
# alternatives keep sites that only offer one progressive file working.
H264_VIDEO_SELECTOR = (
    "bestvideo[vcodec^=avc1][ext=mp4]/bestvideo[vcodec^=avc1]/"
    "bestvideo[ext=mp4]/bestvideo"
)
AAC_AUDIO_SELECTOR = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio"


class PlanError(ValueError):
    """The requested media choice cannot be satisfied."""


def validate_format_id(value: Any) -> str:
    """Return a format id that is safe to place inside a yt-dlp selector."""
    text = str(value if value is not None else "").strip()
    if not text or len(text) > MAX_FORMAT_ID_LENGTH or not FORMAT_ID_RE.match(text):
        raise PlanError("Unsupported format identifier")
    return text


def _present(value) -> bool:
    return bool(value and value != "none")


def is_audio_only(media_format: dict) -> bool:
    """True only when the extractor explicitly says the stream has no video."""
    return media_format.get("vcodec") == "none"


def _is_video_stream(media_format: dict) -> bool:
    return not is_audio_only(media_format)


def _score(media_format: dict) -> tuple[float, float, float]:
    def number(name):
        value = media_format.get(name)
        return float(value) if isinstance(value, (int, float)) and value >= 0 else 0.0

    return number("height"), number("tbr"), number("filesize") or number("filesize_approx")


def plays_everywhere(media_format: dict) -> bool:
    """True for H.264, or when the codec is unknown (plain MP4 links)."""
    vcodec = (media_format.get("vcodec") or "").lower()
    return not vcodec or vcodec.startswith(("avc1", "avc3", "h264"))


def _pick(
    formats: list[dict],
    predicate: Callable[[dict], bool],
    *,
    requested_id: str | None = None,
    prefer: Callable[[dict], Any] | None = None,
) -> dict:
    candidates = [item for item in formats if predicate(item)]
    if requested_id:
        candidates = [item for item in candidates if str(item.get("format_id")) == requested_id]
        if not candidates:
            raise PlanError("Requested format is unavailable")
    if not candidates:
        raise PlanError("No compatible format is available")
    if prefer is not None:
        return max(candidates, key=prefer)
    return max(candidates, key=_score)


def _compatible_rank(media_format: dict):
    """Rank H.264 above a higher-bitrate stream that may not play back."""
    return plays_everywhere(media_format), _score(media_format)


def _snapshot(media_format: dict) -> dict:
    return {
        "id": validate_format_id(media_format.get("format_id")),
        "ext": media_format.get("ext"),
        "protocol": media_format.get("protocol"),
        "vcodec": media_format.get("vcodec", "none"),
        "acodec": media_format.get("acodec", "none"),
        "filesize": media_format.get("filesize") or media_format.get("filesize_approx"),
    }


def quality_options(info: dict) -> list[dict]:
    """One chip per height, flagged when the stream may not play everywhere."""
    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    best_by_height: dict[int, dict] = {}
    for media_format in formats:
        height = media_format.get("height")
        if not height or is_audio_only(media_format):
            continue
        current = best_by_height.get(height)
        if current is None or _compatible_rank(media_format) > _compatible_rank(current):
            best_by_height[height] = media_format

    options = []
    for height in sorted(best_by_height, reverse=True):
        media_format = best_by_height[height]
        compatible = plays_everywhere(media_format)
        label = f"{height}p"
        if not compatible:
            label = f"{height}p {(media_format.get('vcodec') or '').split('.')[0]}"
        options.append({
            "id": str(media_format.get("format_id")),
            "label": label,
            "height": height,
            "codec": media_format.get("vcodec") or "",
            "compatible": compatible,
        })
    return options


def resolve_plan(
    source_url: str,
    format_choice: str,
    requested_format_id: str | None,
    *,
    info: dict,
    playlist_index: int | None = None,
) -> dict:
    """Resolve metadata into a plan whose selectors will not change on retry."""
    if format_choice not in {"audio", "video"}:
        raise PlanError("Invalid format choice")
    if not isinstance(source_url, str) or not source_url:
        raise PlanError("Invalid source URL")

    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    if not formats:
        raise PlanError("No formats returned")

    extractor = info.get("extractor_key") or info.get("extractor")
    video_id = info.get("id")
    if playlist_index is not None:
        video_id = f"{video_id}#{playlist_index}" if video_id else str(playlist_index)
    if not isinstance(extractor, str) or not extractor:
        raise PlanError("Incomplete resource identity")

    requested = validate_format_id(requested_format_id) if requested_format_id else None

    if format_choice == "audio":
        # Many extractors (including the generic one used for direct media
        # links) omit codec fields entirely, so an absent codec means "unknown",
        # not "absent": only an explicit ``none`` rules a stream out.
        audio_only = [item for item in formats if is_audio_only(item)]
        candidates = audio_only or formats
        selected = _pick(candidates, lambda item: True, requested_id=requested)
        streams = [_snapshot(selected)]
        selector = streams[0]["id"]
    else:
        video = _pick(
            formats,
            _is_video_stream,
            requested_id=requested,
            prefer=_compatible_rank,
        )
        streams = [_snapshot(video)]
        selector = streams[0]["id"]
        # A companion audio stream is only needed when the video stream says it
        # has no audio. Unknown means the source is probably already muxed.
        if video.get("acodec") == "none":
            audio = _pick(
                formats,
                is_audio_only,
                prefer=lambda item: (item.get("ext") == "m4a", _score(item)),
            )
            audio_stream = _snapshot(audio)
            streams.append(audio_stream)
            selector = f"{selector}+{audio_stream['id']}"

    return {
        "source_url": source_url,
        "extractor": extractor,
        "video_id": str(video_id),
        "format_choice": format_choice,
        "requested_format_id": requested,
        "playlist_index": playlist_index,
        "streams": streams,
        "format_selector": selector,
    }


_IDENTITY_FIELDS = ("extractor", "video_id", "format_choice", "format_selector")
_STREAM_FIELDS = ("id", "ext", "protocol", "vcodec", "acodec")


def validate_resume(stored: dict, current: dict) -> None:
    """Reject a retry when the source or the selected streams changed."""
    if any(stored.get(name) != current.get(name) for name in _IDENTITY_FIELDS):
        raise PlanError("Source or format changed; start a new download")

    old_streams = stored.get("streams") or []
    new_streams = current.get("streams") or []
    if len(old_streams) != len(new_streams):
        raise PlanError("Source or format changed; start a new download")
    for old, new in zip(old_streams, new_streams):
        if any(old.get(name) != new.get(name) for name in _STREAM_FIELDS):
            raise PlanError("Source or format changed; start a new download")


def selector_for_command(plan: dict) -> str:
    """Validate a stored selector before it is placed in an argv element."""
    selector = plan.get("format_selector")
    if not isinstance(selector, str) or not selector:
        raise PlanError("Missing fixed format selector")
    for part in selector.split("+"):
        if not FORMAT_ID_RE.match(part) or len(part) > MAX_FORMAT_ID_LENGTH:
            raise PlanError("Invalid fixed format selector")
    return selector
