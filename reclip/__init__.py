"""ReClip: a self-hosted video and audio downloader.

The public surface is small on purpose — everything else is an implementation
detail of the download engine:

* :func:`reclip.config.load_settings` reads the environment once;
* :func:`reclip.web.create_app` builds the Flask application;
* :class:`reclip.service.JobService` is the only way to start a download.
"""

from .config import ConfigError, Settings, load_settings
from .errors import Conflict, InvalidRequest, NotFound, ReclipError, Unavailable
from .service import JobService, public_job
from .store import JobStore
from .web import create_app

__all__ = [
    "ConfigError",
    "Conflict",
    "InvalidRequest",
    "JobService",
    "JobStore",
    "NotFound",
    "ReclipError",
    "Settings",
    "Unavailable",
    "create_app",
    "load_settings",
    "public_job",
]

__version__ = "2.0.0"
