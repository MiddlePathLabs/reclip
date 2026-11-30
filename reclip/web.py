"""The HTTP surface.

Routes do three things only: validate the shape of a request, call the service,
and render the result. Anything that can fail with a user-facing message raises
:class:`reclip.errors.ReclipError` and is converted in one place.

Cross-cutting checks live in :func:`_register_guards` and run before any route:
authentication, origin (CSRF) verification and rate limiting.
"""

from __future__ import annotations

import logging
import math

from flask import Flask, jsonify, render_template, request, send_file

from . import netguard, plan as plan_module, ytdlp
from .errors import InvalidRequest, ReclipError
from .retention import RetentionSweeper
from .security import (
    SAFE_METHODS,
    Auth,
    RateLimiter,
    Unauthorized,
    client_ip,
    same_origin,
)
from .service import JobService
from .store import JobStore

log = logging.getLogger(__name__)

MAX_BATCH_URLS = 50
# Endpoints that must stay reachable without a key: the login exchange itself
# and the health probe a container orchestrator calls.
PUBLIC_PATHS = frozenset({"/api/session", "/healthz", "/robots.txt"})


def _payload():
    """Return a JSON object body, or raise a user-facing error.

    ``request.get_json(silent=True)`` keeps a non-JSON body from turning into a
    500, which the original ``request.json`` access did.
    """
    data = request.get_json(silent=True)
    if data is None:
        if request.form:
            data = request.form.to_dict()
        else:
            raise InvalidRequest("Expected a JSON object", code="invalid_body")
    if not isinstance(data, dict):
        raise InvalidRequest("Expected a JSON object", code="invalid_body")
    return data


def _limit(default=50):
    raw = request.args.get("limit", default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, 200))


def create_app(settings, service: JobService | None = None, store: JobStore | None = None,
               *, start_sweeper=True):
    app = Flask(__name__, template_folder="../templates", static_folder="../static")
    app.config["RECLIP_SETTINGS"] = settings
    app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024

    if service is None:
        store = store or JobStore(settings.db_path)
        store.initialize()
        service = JobService(settings, store)
        service.recover()
    app.config["RECLIP_SERVICE"] = service
    app.config["RECLIP_STORE"] = store or service.store
    app.config["RECLIP_AUTH"] = Auth(settings.api_key, max_age=settings.session_max_age,
              secure=settings.cookie_secure)
    app.config["RECLIP_LIMITER"] = RateLimiter(settings.rate_limit, settings.rate_window)
    sweeper = RetentionSweeper(settings, app.config["RECLIP_STORE"])
    app.config["RECLIP_RETENTION"] = sweeper
    if start_sweeper:
        sweeper.start()

    _register_errors(app)
    _register_guards(app)
    _register_routes(app)
    return app


def _register_errors(app):
    @app.errorhandler(ReclipError)
    def handle_reclip_error(error):
        log.info("request failed: %s (%s)", error.message, error.code)
        response = jsonify(error.as_dict())
        response.status_code = error.status
        retry_after = getattr(error, "retry_after", None)
        if retry_after:
            response.headers["Retry-After"] = str(int(retry_after))
        return response

    @app.errorhandler(404)
    def handle_404(_error):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Not found", "code": "not_found"}), 404
        return render_template("index.html",
                               auto_browser_download=app.config["RECLIP_SETTINGS"]
                               .auto_browser_download), 404

    @app.errorhandler(405)
    def handle_405(_error):
        return jsonify({"error": "Method not allowed", "code": "method_not_allowed"}), 405

    @app.errorhandler(413)
    def handle_413(_error):
        return jsonify({"error": "Request body is too large", "code": "too_large"}), 413

    @app.errorhandler(Exception)
    def handle_unexpected(error):
        # Flask re-raises HTTP exceptions; only unexpected failures land here.
        from werkzeug.exceptions import HTTPException

        if isinstance(error, HTTPException):
            return error
        log.exception("unhandled error on %s %s", request.method, request.path)
        return jsonify({"error": "Internal server error", "code": "internal_error"}), 500


def _security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' https: data:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    )
    return response


def _should_rate_limit(path, method):
    """Rate-limit the operations that cost something, not status polling.

    A single downloading card polls its status once a second and "Download All"
    opens several at once, so counting reads would throttle the UI's own
    traffic and surface as a failed download. Reads here are cheap database
    lookups or one file stream; the expensive work all arrives as a POST.
    """
    if path.startswith("/api/") and method not in SAFE_METHODS:
        return True
    return False


def _register_guards(app):
    app.after_request(_security_headers)

    @app.before_request
    def guard():
        settings = app.config["RECLIP_SETTINGS"]
        auth: Auth = app.config["RECLIP_AUTH"]
        limiter: RateLimiter = app.config["RECLIP_LIMITER"]

        # CSRF: a browser may only mutate this site from its own pages.
        if request.path.startswith("/api/") and request.method not in SAFE_METHODS:
            if not same_origin(request):
                raise InvalidRequest("Cross-site request blocked", code="cross_site")

        if request.path.startswith("/api/") and request.path not in PUBLIC_PATHS:
            if not auth.is_authenticated(request):
                raise Unauthorized("Authentication required")

        if _should_rate_limit(request.path, request.method):
            limiter.check((client_ip(request, settings.trust_proxy), request.method))
        return None


def _register_routes(app):
    def svc() -> JobService:
        return app.config["RECLIP_SERVICE"]

    def cfg():
        return app.config["RECLIP_SETTINGS"]

    def checked_url(raw):
        """Validate a target and refuse addresses inside the network."""
        url = ytdlp.validate_url(raw)
        return netguard.check_target(url, allow_private=cfg().allow_private_hosts)

    @app.get("/")
    def index():
        # Downloads stay server-side unless the operator explicitly opts in;
        # the page only ever auto-saves when this flag is on.
        return render_template(
            "index.html", auto_browser_download=cfg().auto_browser_download
        )

    @app.get("/healthz")
    def healthz():
        store = app.config["RECLIP_STORE"]
        sweeper: RetentionSweeper = app.config["RECLIP_RETENTION"]
        try:
            store.count_active()
            usage = sweeper.storage_usage()
        except Exception:
            log.exception("health check failed")
            return jsonify({"status": "error"}), 503
        return jsonify({
            "status": "ok",
            "ytdlp": bool(ytdlp.executable(cfg())),
            "ffmpeg": ytdlp.ffmpeg_available(),
            "active_jobs": store.count_active(),
            "storage": usage,
        })

    @app.get("/robots.txt")
    def robots():
        return "User-agent: *\nDisallow: /\n", 200, {"Content-Type": "text/plain"}

    @app.post("/api/session")
    def create_session():
        """Exchange the API key for a cookie so browser navigation works."""
        auth: Auth = app.config["RECLIP_AUTH"]
        data = _payload()
        response = jsonify({"authenticated": True, "auth_required": auth.enabled})
        if not auth.enabled:
            return response
        if not auth.issue_cookie(response, data.get("key")):
            raise Unauthorized("Invalid API key")
        return response

    @app.delete("/api/session")
    def delete_session():
        auth: Auth = app.config["RECLIP_AUTH"]
        return Auth.clear_cookie(jsonify({"authenticated": False}))

    @app.post("/api/info")
    def get_info():
        data = _payload()
        url = checked_url(data.get("url"))
        result = svc().probe(url)
        return jsonify(_info_payload(result, url))

    @app.post("/api/playlist")
    def get_playlist_info():
        data = _payload()
        url = checked_url(data.get("url"))
        return jsonify({"urls": svc().expand(url)})

    @app.post("/api/download")
    def start_download():
        data = _payload()
        checked_url(data.get("url"))
        job = svc().create(data)
        return jsonify(job)

    @app.get("/api/status/<job_id>")
    def check_status(job_id):
        return jsonify(svc().status(_job_id(job_id)))

    @app.get("/api/file/<job_id>")
    def download_file(job_id):
        path = svc().file_path(_job_id(job_id))
        job = svc().status(job_id)
        return send_file(
            path,
            as_attachment=True,
            download_name=job.get("filename") or path.name,
            conditional=True,
            max_age=0,
        )

    @app.get("/api/jobs")
    def list_jobs():
        jobs, cursor = svc().list(limit=_limit(), cursor=request.args.get("cursor"))
        return jsonify({"jobs": jobs, "next_cursor": cursor})

    @app.get("/api/history")
    def history():
        return jsonify({"jobs": svc().history()})

    @app.get("/api/thumb/<job_id>")
    def thumbnail(job_id):
        path = svc().thumbnail_path(_job_id(job_id))
        response = send_file(path, conditional=True, max_age=86400)
        response.headers.setdefault("Content-Security-Policy", "default-src 'none'")
        return response

    @app.get("/api/storage")
    def storage():
        sweeper: RetentionSweeper = app.config["RECLIP_RETENTION"]
        return jsonify(sweeper.storage_usage())

    @app.post("/api/jobs/<job_id>/resume")
    def resume_job(job_id):
        return jsonify(svc().resume(_job_id(job_id)))

    @app.post("/api/jobs/<job_id>/restart")
    def restart_job(job_id):
        return jsonify(svc().restart(_job_id(job_id)))

    @app.post("/api/jobs/<job_id>/cancel")
    def cancel_job(job_id):
        return jsonify(svc().cancel(_job_id(job_id)))

    @app.delete("/api/jobs/<job_id>")
    def delete_job(job_id):
        return jsonify(svc().delete(_job_id(job_id)))

    @app.post("/api/batch/download")
    def batch_download():
        data = _payload()
        urls = data.get("urls")
        if not isinstance(urls, list) or not urls:
            raise InvalidRequest("No URLs provided", code="invalid_body")
        if len(urls) > MAX_BATCH_URLS:
            raise InvalidRequest(
                f"At most {MAX_BATCH_URLS} URLs per batch", code="too_many_urls"
            )
        base = {key: data[key] for key in ("format", "format_id") if key in data}
        jobs = []
        for raw in urls:
            payload = dict(base, url=raw)
            try:
                checked_url(raw)
                jobs.append({"url": raw, **svc().create(payload)})
            except ReclipError as exc:
                jobs.append({"url": raw, "error": exc.message, "code": exc.code})
        return jsonify({"jobs": jobs})


def _job_id(value):
    if not isinstance(value, str) or not value.isalnum() or len(value) != 32:
        raise InvalidRequest("Invalid job id", code="invalid_job_id")
    return value


def _info_payload(result, url):
    """Shape metadata for the UI, keeping the original fields intact."""
    entry = result.info
    payload = {
        "url": url,
        "title": entry.get("title") or "",
        "thumbnail": _thumbnail(entry),
        "duration": _number(entry.get("duration")),
        "uploader": entry.get("uploader") or "",
        "formats": plan_module.quality_options(entry),
        "audio_formats": plan_module.audio_options(entry),
        "export_formats": sorted(plan_module.EXPORT_FORMATS),
    }
    if result.is_multi:
        # Multi-video posts (X, Reddit galleries) return one entry per video;
        # offer each of them rather than silently keeping the first.
        payload["multiple"] = True
        payload["videos"] = [
            {
                "playlist_index": index,
                "title": item.get("title") or "",
                "thumbnail": _thumbnail(item),
                "duration": _number(item.get("duration")),
                "uploader": item.get("uploader") or "",
                "formats": plan_module.quality_options(item),
                "audio_formats": plan_module.audio_options(item),
            }
            for index, item in enumerate(result.entries, start=1)
        ]
    return payload


def _thumbnail(entry):
    value = entry.get("thumbnail")
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    thumbs = entry.get("thumbnails")
    if isinstance(thumbs, list):
        for item in reversed(thumbs):
            if isinstance(item, dict):
                candidate = item.get("url")
                if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                    return candidate
    return ""


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value
