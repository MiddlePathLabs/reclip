"""Runtime configuration, read from the environment once at startup.

Every value is validated here rather than at the point of use, so a typo in a
container's environment fails immediately with a message that names the
variable instead of surfacing later as a confusing download error.
"""

from __future__ import annotations

import os

from dataclasses import dataclass, field
from pathlib import Path

_ENV_PREFIX = "RECLIP_"
_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}


class ConfigError(ValueError):
    """An environment variable is present but unusable."""


def _env(name):
    """Return a stripped environment value, or ``None`` when unset/blank."""
    raw = os.environ.get(_ENV_PREFIX + name)
    if raw is None:
        other = _EXTRA_ENV.get(name)
        if other is None:
            return None
        raw = os.environ.get(other)
    if raw is None:
        return None
    raw = raw.strip()
    return raw or None


# Names we accept without the RECLIP_ prefix because upstream PRs and existing
# deployments already use them; RECLIP_* always wins.
_EXTRA_ENV = {
    "COOKIES_FILE": "YTDLP_COOKIES_FILE",
    "PROXY": "YTDLP_PROXY",
    "USER_AGENT": "YTDLP_USER_AGENT",
    "YTDLP_BIN": "YT_DLP_BIN",
}


def _int(name, default, *, minimum=0, maximum=None):
    raw = _env(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{_ENV_PREFIX}{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{_ENV_PREFIX}{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{_ENV_PREFIX}{name} must be <= {maximum}, got {value}")
    return value


def _float(name, default, *, minimum=0.0, maximum=None):
    raw = _env(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{_ENV_PREFIX}{name} must be a number, got {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{_ENV_PREFIX}{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{_ENV_PREFIX}{name} must be <= {maximum}, got {value}")
    return value


def _flag(name, default=False):
    raw = _env(name)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{_ENV_PREFIX}{name} must be one of 1/0, true/false, on/off, got {raw!r}")


def _path(name, default, *, base):
    raw = _env(name)
    candidate = Path(os.path.expanduser(os.path.expandvars(raw))) if raw else Path(default)
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate.resolve()


def _choice(name, default, allowed):
    raw = _env(name)
    if raw is None:
        return default
    value = raw.lower()
    if value not in allowed:
        options = ", ".join(sorted(allowed))
        raise ConfigError(f"{_ENV_PREFIX}{name} must be one of {options}, got {raw!r}")
    return value


_BYTE_UNITS = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}


def _optional_bytes(name):
    """Parse a size such as ``500``, ``500MB`` or ``2G``; empty means no limit."""
    raw = _env(name)
    if raw is None:
        return None
    text = raw.strip().lower().rstrip("b")
    unit = text[-1] if text and text[-1] in _BYTE_UNITS else ""
    number = text[:-1] if unit else text
    try:
        value = float(number)
    except ValueError:
        raise ConfigError(f"{_ENV_PREFIX}{name} must be a size such as 500MB, got {raw!r}") from None
    if value < 0:
        raise ConfigError(f"{_ENV_PREFIX}{name} must not be negative")
    return int(value * _BYTE_UNITS[unit])


def _optional_float(name, *, minimum=0.0):
    raw = _env(name)
    if raw is None:
        return None
    return _float(name, None, minimum=minimum)


@dataclass(frozen=True)
class Settings:
    """Immutable view of the configuration the process was started with."""

    download_dir: Path
    data_dir: Path
    host: str
    port: int
    log_level: str

    # yt-dlp budgets, in seconds. ``prepare`` bounds the pre-download phase
    # (extractor work), ``idle`` bounds a stall while bytes are expected,
    # ``process`` bounds ffmpeg/merge work and ``attempt`` is the hard ceiling.
    prepare_timeout: float
    idle_timeout: float
    process_timeout: float
    attempt_timeout: float
    probe_timeout: float
    playlist_timeout: float

    # yt-dlp network behaviour.
    socket_timeout: float
    extractor_retries: int
    fragment_retries: int
    concurrent_fragments: int
    http_retries: int
    progress_interval: float

    # Media naming and presentation.
    filename_max_chars: int
    filename_max_bytes: int
    write_thumbnails: bool
    auto_browser_download: bool

    # History and retention.
    history_limit: int
    delete_untracked: bool

    # Concurrency and resource limits.
    max_downloads: int
    max_probes: int
    max_storage_bytes: int | None
    retention_hours: float | None
    sweep_interval: float

    # Access control.
    api_key: str | None
    trust_proxy: bool
    rate_limit: int
    rate_window: float
    allow_private_hosts: bool
    session_max_age: int
    cookie_secure: bool

    # Deployment-level yt-dlp options; never client supplied.
    cookies_file: Path | None
    proxy: str | None
    user_agent: str | None
    ytdlp_bin: str | None
    extra_ytdlp_args: tuple[str, ...] = field(default_factory=tuple)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobs.sqlite3"

    @property
    def runtime_lock_path(self) -> Path:
        return self.data_dir / "runtime.lock"

    def ensure_directories(self) -> None:
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)


def _extra_args(name):
    raw = _env(name)
    if raw is None:
        return ()
    # A newline- or space-separated list of *options only*; the values are
    # appended in order, never interpreted by a shell.
    parts = [part for chunk in raw.splitlines() for part in chunk.split(" ") if part]
    for part in parts:
        if not part.startswith("-"):
            raise ConfigError(
                f"{_ENV_PREFIX}{name} may only contain yt-dlp options, got {part!r}"
            )
    return tuple(parts)


def load_settings() -> Settings:
    """Build :class:`Settings` from the process environment."""
    base = Path(__file__).resolve().parent.parent
    download_dir = _path("DOWNLOAD_DIR", base / "downloads", base=base)
    data_dir = _path("DATA_DIR", base / "data", base=base)

    level = _env("LOG_LEVEL")
    level = level.upper() if level else "INFO"
    if level not in _LOG_LEVELS:
        raise ConfigError(
            f"{_ENV_PREFIX}LOG_LEVEL must be one of {', '.join(sorted(_LOG_LEVELS))}, got {level!r}"
        )

    cookies_raw = _env("COOKIES_FILE")
    cookies_file = None
    if cookies_raw:
        cookies_file = Path(os.path.expanduser(cookies_raw))
        if not cookies_file.is_absolute():
            cookies_file = (base / cookies_file).resolve()

    # A cookies file holds live session credentials. Refuse to start with a
    # path that does not exist (silent no-auth downloads are worse than a clear
    # error) and with one inside the media directory, where it could be served
    # back or swept.
    if cookies_file is not None:
        if not cookies_file.is_file():
            raise ConfigError(
                f"RECLIP_COOKIES_FILE points at {cookies_file}, which is not a file"
            )
        try:
            cookies_file.resolve().relative_to(download_dir)
        except ValueError:
            pass
        else:
            raise ConfigError(
                "RECLIP_COOKIES_FILE must not live inside the download directory"
            )

    settings = Settings(
        download_dir=download_dir,
        data_dir=data_dir,
        host=_env("HOST") or "127.0.0.1",
        port=_int("PORT", 8899, minimum=1, maximum=65535),
        log_level=level,
        prepare_timeout=_float("PREPARE_TIMEOUT", 120.0, minimum=5.0),
        idle_timeout=_float("IDLE_TIMEOUT", 300.0, minimum=5.0),
        process_timeout=_float("PROCESS_TIMEOUT", 1800.0, minimum=5.0),
        attempt_timeout=_float("ATTEMPT_TIMEOUT", 14400.0, minimum=30.0),
        probe_timeout=_float("PROBE_TIMEOUT", 90.0, minimum=5.0),
        playlist_timeout=_float("PLAYLIST_TIMEOUT", 120.0, minimum=5.0),
        socket_timeout=_float("SOCKET_TIMEOUT", 30.0, minimum=1.0),
        extractor_retries=_int("EXTRACTOR_RETRIES", 3, maximum=50),
        fragment_retries=_int("FRAGMENT_RETRIES", 10, maximum=100),
        concurrent_fragments=_int("CONCURRENT_FRAGMENTS", 4, minimum=1, maximum=32),
        http_retries=_int("HTTP_RETRIES", 5, maximum=50),
        progress_interval=_float("PROGRESS_INTERVAL", 0.5, minimum=0.1, maximum=10.0),
        filename_max_chars=_int("FILENAME_MAX_CHARS", 100, minimum=16, maximum=200),
        filename_max_bytes=_int("FILENAME_MAX_BYTES", 180, minimum=32, maximum=255),
        write_thumbnails=_flag("WRITE_THUMBNAILS", True),
        auto_browser_download=_flag("AUTO_BROWSER_DOWNLOAD", False),
        history_limit=_int("HISTORY_LIMIT", 100, minimum=1, maximum=1000),
        delete_untracked=_flag("DELETE_UNTRACKED", False),
        max_downloads=_int("MAX_DOWNLOADS", 3, minimum=1, maximum=32),
        max_probes=_int("MAX_PROBES", 4, minimum=1, maximum=32),
        max_storage_bytes=_optional_bytes("MAX_STORAGE_BYTES"),
        retention_hours=_optional_float("RETENTION_HOURS", minimum=0.1),
        sweep_interval=_float("SWEEP_INTERVAL", 300.0, minimum=10.0),
        api_key=_env("API_KEY") or None,
        trust_proxy=_flag("TRUST_PROXY", False),
        rate_limit=_int("RATE_LIMIT", 120, minimum=0, maximum=100000),
        rate_window=_float("RATE_WINDOW", 60.0, minimum=1.0),
        allow_private_hosts=_flag("ALLOW_PRIVATE_HOSTS", False),
        session_max_age=_int("SESSION_MAX_AGE", 604800, minimum=60),
        cookie_secure=_flag("COOKIE_SECURE", False),
        cookies_file=cookies_file,
        proxy=_env("PROXY"),
        user_agent=_env("USER_AGENT"),
        ytdlp_bin=_env("YTDLP_BIN"),
        extra_ytdlp_args=_extra_args("YTDLP_ARGS"),
    )
    return settings
