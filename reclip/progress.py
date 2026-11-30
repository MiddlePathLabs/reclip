"""Parsing of the structured progress lines yt-dlp writes to stdout.

Scraping ``[download]  42.3%`` breaks whenever yt-dlp rewords its output, and
it cannot express fragment counts or post-processing. Instead the command
builder asks yt-dlp for JSON snapshots and everything here works on an
allowlisted, type-checked subset of that JSON.
"""

from __future__ import annotations

import json
import math

DOWNLOAD_PREFIX = "RECLIP_PROGRESS "
POSTPROCESS_PREFIX = "RECLIP_POSTPROCESS "
FINAL_PREFIX = "RECLIP_FINAL "
ERROR_PREFIX = "ERROR:"

MAX_LINE_LENGTH = 16 * 1024


def _number(value, *, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if integer and not isinstance(value, int):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def parse_line(line):
    """Parse one progress line into a small event, or ``None``.

    Unrecognised output is deliberately not an error: yt-dlp mixes diagnostics
    into the same stream and callers report those separately.
    """
    if not isinstance(line, str) or not line or len(line) > MAX_LINE_LENGTH:
        return None

    if line.startswith(FINAL_PREFIX):
        try:
            path = json.loads(line[len(FINAL_PREFIX):])
        except ValueError:
            return None
        if not isinstance(path, str) or not path:
            return None
        return {"kind": "final", "path": path}

    if line.startswith(DOWNLOAD_PREFIX):
        kind, payload = "download", line[len(DOWNLOAD_PREFIX):]
    elif line.startswith(POSTPROCESS_PREFIX):
        kind, payload = "postprocess", line[len(POSTPROCESS_PREFIX):]
    else:
        return None

    try:
        data = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return {"kind": kind, "data": data}


def normalize_download(data, now):
    """Return a bounded progress snapshot for the current stream."""
    if not isinstance(data, dict):
        data = {}

    downloaded = _number(data.get("downloaded_bytes"), integer=True)
    total = _number(data.get("total_bytes"), integer=True)
    estimate = _number(data.get("total_bytes_estimate"), integer=True)

    total_is_estimate = False
    selected = total if total else None
    if selected is None and estimate:
        selected = estimate
        total_is_estimate = True

    percent = None
    if downloaded is not None and selected:
        percent = min(100.0, max(0.0, downloaded / selected * 100.0))

    return {
        "scope": "current_stream",
        "status": data.get("status") if isinstance(data.get("status"), str) else None,
        "percent": percent,
        "downloaded_bytes": downloaded,
        "total_bytes": selected,
        "total_is_estimate": total_is_estimate,
        "speed_bps": _number(data.get("speed")),
        "eta_seconds": _number(data.get("eta")),
        "fragment_index": _number(data.get("fragment_index"), integer=True),
        "fragment_count": _number(data.get("fragment_count"), integer=True),
        "updated_at": now,
    }


def normalize_postprocess(data, now):
    if not isinstance(data, dict):
        data = {}
    stage = data.get("postprocessor")
    return {
        "scope": "postprocess",
        "stage": stage if isinstance(stage, str) else None,
        "updated_at": now,
    }


def error_lines(line):
    """Return the message of an ``ERROR:`` line, or ``None``."""
    if not isinstance(line, str):
        return None
    stripped = line.strip()
    if stripped.startswith(ERROR_PREFIX):
        message = stripped[len(ERROR_PREFIX):].strip()
        return message or None
    return None


def summarize_error(lines, *, fallback):
    """Pick the most useful message from collected error lines."""
    for message in reversed(lines):
        if message:
            return message
    return fallback
