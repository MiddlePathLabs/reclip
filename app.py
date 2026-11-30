"""WSGI entry point.

``gunicorn app:app`` and ``python app.py`` both end up here. The data directory
is locked before the database is opened so that a second process sharing the
volume fails loudly at startup instead of resuming jobs it does not own.
"""

from __future__ import annotations

import atexit
import logging
import signal
import sys

from reclip.config import ConfigError, load_settings
from reclip.errors import Unavailable
from reclip.runtime import RuntimeGuard, RuntimeLockError
from reclip.service import JobService
from reclip.store import JobStore
from reclip.web import create_app

log = logging.getLogger(__name__)


def _build():
    settings = load_settings()
    settings.ensure_directories()

    guard = RuntimeGuard(settings.runtime_lock_path)
    epoch = guard.acquire()

    store = JobStore(settings.db_path)
    store.initialize()
    # Recorded so an operator can tell which boot of the machine wrote the rows.
    store.meta_set("runtime_epoch", epoch)

    service = JobService(settings, store)
    service.recover()

    app = create_app(settings, service=service, store=store)
    sweeper = app.config["RECLIP_RETENTION"]

    def _shutdown(*_args):
        log.info("shutting down: stopping downloads and the sweeper")
        sweeper.stop()
        service.shutdown()
        guard.close()

    atexit.register(_shutdown)
    for name in ("SIGTERM", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: _shutdown())

    return settings, app


try:
    settings, app = _build()
except ConfigError as exc:
    sys.stderr.write(f"Configuration error: {exc}\n")
    raise SystemExit(2) from exc
except (Unavailable, RuntimeLockError) as exc:
    sys.stderr.write(f"Startup failed: {exc}\n")
    raise SystemExit(1) from exc


if __name__ == "__main__":
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    log.info("ReClip listening on http://%s:%s", settings.host, settings.port)
    app.run(host=settings.host, port=settings.port, threaded=True)
