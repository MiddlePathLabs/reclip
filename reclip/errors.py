"""Errors shared by the download engine, the web API and the CLI.

The API maps each of these onto a status code, so every user-visible failure
has exactly one place that decides how it is reported.
"""


class ReclipError(Exception):
    """Base class for failures that are safe to show a user."""

    status = 500
    code = "internal_error"

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code

    def as_dict(self):
        return {"error": self.message, "code": self.code}


class InvalidRequest(ReclipError):
    """The caller asked for something we will not do."""

    status = 400
    code = "invalid_request"


class ExtractionFailed(InvalidRequest):
    """yt-dlp could not make sense of the URL the caller supplied.

    This is a 400, not a 500: the request was well formed but the target could
    not be processed. The original API answered 400 here too, so clients that
    already handle that keep working.
    """

    code = "extraction_failed"


class NotFound(ReclipError):
    """The requested job, attempt or file does not exist."""

    status = 404
    code = "not_found"


class Conflict(ReclipError):
    """The request is valid but the job is in the wrong state for it."""

    status = 409
    code = "conflict"


class Unavailable(ReclipError):
    """A dependency (yt-dlp, ffmpeg, disk space) is missing or exhausted."""

    status = 503
    code = "unavailable"
