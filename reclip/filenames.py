"""Turning a media title into a filename that is safe to send and to store.

A title comes from the remote site, so it can contain path separators, CR/LF
(which a ``Content-Disposition`` header cannot carry) or nothing legible at
all. Everything that reaches a header or a filesystem name goes through here.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import PurePosixPath

# Extensions we are willing to hand back to a browser as a download.
MEDIA_EXTENSIONS = frozenset({
    ".3g2", ".3gp", ".aac", ".ac3", ".aiff", ".alac", ".ape", ".asf", ".avi",
    ".caf", ".dts", ".flac", ".flv", ".gif", ".m2ts", ".m2v", ".m4a", ".m4v",
    ".mka", ".mkv", ".mov", ".mp2", ".mp3", ".mp4", ".mpeg", ".mpg", ".mts",
    ".ogg", ".ogv", ".opus", ".rm", ".rmvb", ".ts", ".vob", ".wav", ".webm",
    ".wma", ".wmv",
})

_FORBIDDEN = set('\\/:*?"<>|')
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{suffix}" for prefix in ("COM", "LPT") for suffix in "123456789"
}

_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class InvalidFilename(ValueError):
    """The inputs cannot produce a safe name."""


def normalize_stem(title, *, max_chars, max_bytes):
    """Collapse a title into a readable, filesystem- and header-safe stem."""
    stem = unicodedata.normalize("NFC", title if isinstance(title, str) else "")
    # Collapse whitespace first so multi-line titles stay readable instead of
    # running their words together once the newlines are removed.
    stem = " ".join(stem.split())
    stem = "".join("_" if char in _FORBIDDEN else char for char in stem)
    stem = "".join(char for char in stem if not unicodedata.category(char).startswith("C"))
    stem = stem.strip(" .")
    # Leading dots would produce hidden files and ".." style segments.
    stem = stem.lstrip(".").strip()
    if stem.split(".", 1)[0].strip().upper() in _RESERVED:
        stem = f"media-{stem}"
    stem = stem[:max_chars].rstrip(" .")
    while stem and len(stem.encode("utf-8")) > max_bytes:
        stem = stem[:-1].rstrip(" .")
    return stem


def build_filename(title, job_id, extension, *, max_chars=100, max_bytes=180):
    """Return a safe, deterministic browser-facing name for a finished job."""
    if not isinstance(job_id, str) or not _JOB_ID_RE.match(job_id):
        raise InvalidFilename("Invalid job id")
    if not isinstance(extension, str) or extension.lower() not in MEDIA_EXTENSIONS:
        raise InvalidFilename("Unsupported media extension")

    ext = extension.lower()
    stem = normalize_stem(title, max_chars=max_chars, max_bytes=max_bytes - len(ext))
    if stem.lower().endswith(ext):
        stem = stem[: -len(ext)].rstrip(" .")
    if not any(unicodedata.category(char)[0] in "LNS" for char in stem):
        stem = f"download-{job_id[:8]}"
    return stem + ext


def extension_of(relative_path):
    """Return the lowercased extension of a stored relative path."""
    if not isinstance(relative_path, str) or not relative_path:
        return ""
    # Normalise separators for suffix extraction only, never for file access.
    return PurePosixPath(relative_path.replace("\\", "/")).suffix.lower()


# Physical (on-disk) names look like ``Title [job_id].ext``; the bracketed job
# id is what makes the name collision-free and lets a stored name be traced
# back to its job row.
_PHYSICAL_NAME_RE = re.compile(
    r"^(?P<stem>.+) \[(?P<job>[0-9a-f]{32})\](?: \((?P<n>\d+)\))?(?P<ext>\.[^.]+)$"
)
_THUMB_SUFFIX = "-thumb"


def build_physical_filename(title, job_id, extension, *, max_chars=100,
                            max_bytes=180, disambiguator=0):
    """Return the on-disk name for a finished job: ``Title [job_id].ext``.

    The `` [job_id]`` suffix (and, on a collision, `` (n)``) plus the extension
    are reserved before the title is truncated, so the whole name always stays
    inside the character and UTF-8 byte budgets.
    """
    if not isinstance(job_id, str) or not _JOB_ID_RE.match(job_id):
        raise InvalidFilename("Invalid job id")
    if not isinstance(extension, str) or extension.lower() not in MEDIA_EXTENSIONS:
        raise InvalidFilename("Unsupported media extension")

    ext = extension.lower()
    suffix = f" [{job_id}]"
    if disambiguator:
        suffix += f" ({disambiguator})"
    reserved = len((suffix + ext).encode("utf-8"))
    if reserved >= max_bytes:
        raise InvalidFilename("No room left for the title within the byte budget")

    stem = normalize_stem(
        title,
        max_chars=max(1, max_chars - len(suffix) - len(ext)),
        max_bytes=max_bytes - reserved,
    )
    if stem.lower().endswith(ext):
        stem = stem[: -len(ext)].rstrip(" .")
    if not any(unicodedata.category(char)[0] in "LNS" for char in stem):
        stem = f"download-{job_id[:8]}"
    return f"{stem}{suffix}{ext}"


def job_id_of_stored_name(filename):
    """Return the job id a stored file name provably belongs to, or ``None``.

    Recognises the current ``Title [job_id].ext`` convention (with optional
    `` (n)`` disambiguator) and the legacy ``job_id.ext`` / ``job_id-thumb.ext``
    names, so old database rows and old files keep being attributable. A name
    that matches no convention returns ``None`` — callers must never treat a
    name alone as proof of ownership.
    """
    if not isinstance(filename, str) or not filename or "/" in filename or "\\" in filename:
        return None
    match = _PHYSICAL_NAME_RE.match(filename)
    if match:
        return match.group("job")
    stem, dot, _ext = filename.rpartition(".")
    if not dot:
        return None
    if _JOB_ID_RE.match(stem):
        return stem
    if stem.endswith(_THUMB_SUFFIX):
        candidate = stem[: -len(_THUMB_SUFFIX)]
        if _JOB_ID_RE.match(candidate):
            return candidate
    return None
