"""Resolving a media choice into a pinned, resumable yt-dlp selector.

Resolution happens once, against the metadata the user was shown, and the
resulting plan is stored with the job. A retry therefore re-downloads the same
streams instead of silently following whatever "best" means today, which is
what makes a resumed download trustworthy.

The export format decides both the container and whether audio is extracted;
the plan records the expected file extension so the finished file can be
identified without guessing.
"""

from __future__ import annotations

import re
from typing import Any, Callable

FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MAX_FORMAT_ID_LENGTH = 64

# Containers we can produce without re-encoding the video stream.
VIDEO_FORMATS = ("mp4", "mkv", "mov")
AUDIO_FORMATS = ("mp3", "m4a", "opus", "flac", "wav")
EXPORT_FORMATS = frozenset(VIDEO_FORMATS + AUDIO_FORMATS)
# The original two-value contract, still accepted from older clients.
LEGACY_FORMATS = {"video": "mp4", "audio": "mp3"}

# Prefer streams that play everywhere: H.264 video, AAC audio. The trailing
# alternatives keep sites that only offer one progressive file working.
H264_VIDEO_SELECTOR = (
    "bestvideo[vcodec^=avc1][ext=mp4]/bestvideo[vcodec^=avc1]/"
    "bestvideo[ext=mp4]/bestvideo"
)
AAC_AUDIO_SELECTOR = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio"

_CODEC_FAMILIES = (
    ("h264", ("avc1", "avc3", "h264")),
    ("vp9", ("vp9", "vp09")),
    ("av1", ("av01", "av1")),
    ("h265", ("hev1", "hvc1", "h265")),
)


class PlanError(ValueError):
    """The requested media choice cannot be satisfied."""


def normalize_format(value: Any) -> str:
    """Map a requested export format (or legacy alias) onto a supported one."""
    if value is None or value == "":
        return "mp4"
    if not isinstance(value, str):
        raise PlanError("Invalid format")
    text = value.strip().lower()
    text = LEGACY_FORMATS.get(text, text)
    if text not in EXPORT_FORMATS:
        supported = ", ".join(sorted(EXPORT_FORMATS))
        raise PlanError(f"Unsupported format; choose one of {supported}")
    return text


def is_audio_format(export_format: str) -> bool:
    return export_format in AUDIO_FORMATS


def extension_for(export_format: str) -> str:
    return f".{export_format}"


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


def codec_family(vcodec: Any) -> str:
    """Reduce a codec string such as ``avc1.640028`` to a chip-sized label."""
    text = (vcodec or "").lower() if isinstance(vcodec, str) else ""
    if not text or text == "none":
        return ""
    for name, prefixes in _CODEC_FAMILIES:
        if text.startswith(prefixes):
            return name
    return text.split(".")[0]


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
    """One option per (height, codec), H.264 first at each height.

    Offering each codec separately lets a user deliberately pick VP9/AV1 at a
    given height while the first chip at every height is the one that plays
    everywhere.
    """
    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    best: dict[tuple[int, str], dict] = {}
    for media_format in formats:
        height = media_format.get("height")
        if not height or is_audio_only(media_format):
            continue
        family = codec_family(media_format.get("vcodec"))
        key = (height, family)
        current = best.get(key)
        if current is None or _score(media_format) > _score(current):
            best[key] = media_format

    options = []
    for (height, family) in sorted(
        best, key=lambda key: (-key[0], not plays_everywhere(best[key]), key[1])
    ):
        media_format = best[(height, family)]
        compatible = plays_everywhere(media_format)
        label = f"{height}p"
        if not compatible and family:
            label = f"{height}p {family}"
        options.append({
            "id": str(media_format.get("format_id")),
            "label": label,
            "height": height,
            "codec": media_format.get("vcodec") or "",
            "codec_family": family,
            "compatible": compatible,
        })
    return options


def audio_options(info: dict) -> list[dict]:
    """Bitrates available for an audio-only download, best first."""
    formats = [item for item in (info.get("formats") or []) if isinstance(item, dict)]
    seen: dict[int, dict] = {}
    for media_format in sorted(formats, key=_score, reverse=True):
        if not is_audio_only(media_format):
            continue
        bitrate = media_format.get("abr") or media_format.get("tbr")
        if not isinstance(bitrate, (int, float)) or bitrate <= 0:
            continue
        rounded = int(round(bitrate))
        if rounded in seen:
            continue
        try:
            format_id = validate_format_id(media_format.get("format_id"))
        except PlanError:
            continue
        seen[rounded] = {"id": format_id, "abr": rounded, "label": f"{rounded} kbps"}
    return list(seen.values())


def resolve_plan(
    source_url: str,
    export_format: str,
    requested_format_id: str | None,
    *,
    info: dict,
    playlist_index: int | None = None,
) -> dict:
    """Resolve metadata into a plan whose selectors will not change on retry."""
    try:
        export = normalize_format(export_format)
    except PlanError:
        raise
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
    audio_export = is_audio_format(export)

    if audio_export:
        # Many extractors (including the generic one used for direct media
        # links) omit codec fields entirely, so an absent codec means "unknown",
        # not "absent": only an explicit ``none`` rules a stream out.
        audio_only = [item for item in formats if is_audio_only(item)]
        selected = _pick(audio_only or formats, lambda item: True, requested_id=requested)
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
        "export_format": export,
        "kind": "audio" if audio_export else "video",
        "extension": extension_for(export),
        "requested_format_id": requested,
        "playlist_index": playlist_index,
        "streams": streams,
        "format_selector": selector,
    }


_IDENTITY_FIELDS = (
    "extractor", "video_id", "export_format", "kind", "format_selector",
)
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
