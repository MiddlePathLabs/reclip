"""Command-line and agent interface over the same engine the web UI uses.

Nothing here re-implements downloading: the CLI builds a
:class:`reclip.service.JobService` against the configured directories, creates
a job exactly as the HTTP API does, and waits for it. Every command accepts
``--json`` so an agent can consume the result without parsing prose.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time

from . import plan as plan_module
from . import ytdlp
from .config import ConfigError, load_settings
from .errors import ReclipError
from .runtime import RuntimeGuard, RuntimeLockError
from .service import JobService
from .store import JobStore

TERMINAL = {"completed", "failed", "cancelled"}


def build_service(settings):
    settings.ensure_directories()
    store = JobStore(settings.db_path)
    store.initialize()
    service = JobService(settings, store)
    service.recover()
    return service


def _emit(payload, as_json, human):
    if as_json:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        human(payload)
    return 0


def _human_info(payload):
    print(payload.get("title") or "(untitled)")
    if payload.get("uploader"):
        print(f"  by {payload['uploader']}")
    if payload.get("duration"):
        print(f"  {int(payload['duration'])}s")
    for option in payload.get("formats") or []:
        marker = "" if option.get("compatible", True) else "  (may not play everywhere)"
        print(f"  {option['label']:<14} id={option['id']}{marker}")


def cmd_info(args, settings):
    payload = ytdlp.fetch_info(settings, args.url)
    from .web import _info_payload

    info = _info_payload(payload, args.url)
    return _emit(info, args.json, _human_info)


def cmd_playlist(args, settings):
    urls = ytdlp.fetch_playlist(settings, args.url)

    def human(values):
        for value in values:
            print(value)

    return _emit(urls, args.json, human)


def _quality_format_id(info_entry, max_height):
    """Pick the best compatible format at or below *max_height*."""
    options = plan_module.quality_options(info_entry)
    if not options:
        return None
    candidates = [option for option in options if option["height"] <= max_height]
    if not candidates:
        return None
    candidates.sort(key=lambda option: (option["compatible"], option["height"]), reverse=True)
    return candidates[0]["id"]


def cmd_download(args, settings):
    service = build_service(settings)
    results = []
    failures = 0

    for url in args.urls:
        payload = {"url": url, "format": args.format}
        if args.quality:
            probe = ytdlp.fetch_info(settings, url)
            payload["format_id"] = _quality_format_id(probe.info, args.quality)
        try:
            job = service.create(payload, title_override=args.name)
        except ReclipError as exc:
            failures += 1
            results.append({"url": url, "error": exc.message, "code": exc.code})
            if not args.json:
                print(f"failed to start {url}: {exc.message}", file=sys.stderr)
            continue

        final = _wait(service, job["job_id"], timeout=args.timeout)
        results.append(final)
        if final["state"] != "completed":
            failures += 1
        if not args.json:
            if final["state"] == "completed":
                print(f"{final.get('filename')}  ({final.get('size_bytes')} bytes)")
            else:
                print(f"{url}: {final.get('error') or final['state']}", file=sys.stderr)

    if args.json:
        _emit({"jobs": results}, True, lambda _payload: None)
    return 1 if failures else 0


def _wait(service, job_id, timeout=600.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = service.status(job_id)
        if status["state"] in TERMINAL:
            return status
        time.sleep(0.25)
    return service.status(job_id)


def cmd_status(args, settings):
    service = build_service(settings)
    return _emit(service.status(args.job_id), args.json, _human_status)


def _human_status(payload):
    print(f"{payload['job_id']}  {payload['state']}")
    if payload.get("title"):
        print(f"  {payload['title']}")
    if payload.get("filename"):
        print(f"  {payload['filename']}")
    if payload.get("error"):
        print(f"  {payload['error']}")


def cmd_jobs(args, settings):
    service = build_service(settings)
    jobs, cursor = service.list(limit=args.limit)

    def human(values):
        for job in values:
            label = job.get("title") or job.get("filename") or job["job_id"]
            print(f"{job['job_id']}  {job['state']:<12} {label}")

    return _emit({"jobs": jobs, "next_cursor": cursor}, args.json, human)


def cmd_history(args, settings):
    service = build_service(settings)
    jobs = service.history(limit=args.limit)

    def human(values):
        for job in values:
            state = "available" if job.get("available") else "removed"
            print(f"{job['job_id']}  {state:<10} {job.get('filename') or '-'}")

    return _emit({"jobs": jobs}, args.json, human)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="reclip", description="Download video and audio through ReClip's engine."
    )
    parser.add_argument("--log-level", default=None, help="CRITICAL/ERROR/WARNING/INFO/DEBUG")
    subparsers = parser.add_subparsers(dest="command", required=True)

    info = subparsers.add_parser("info", help="print metadata for one URL")
    info.add_argument("url")
    info.add_argument("--json", action="store_true")
    info.set_defaults(func=cmd_info)

    playlist = subparsers.add_parser("playlist", help="expand a playlist into URLs")
    playlist.add_argument("url")
    playlist.add_argument("--json", action="store_true")
    playlist.set_defaults(func=cmd_playlist)

    download = subparsers.add_parser("download", help="download one or more URLs")
    download.add_argument("urls", nargs="+")
    download.add_argument(
        "--format", default="mp4",
        choices=sorted(plan_module.EXPORT_FORMATS),
        help="export format (default: mp4)",
    )
    download.add_argument("--quality", type=int, default=None,
                          help="maximum video height, e.g. 720")
    download.add_argument("--name", default=None,
                          help="filename stem to use instead of the media title")
    download.add_argument("--timeout", type=float, default=3600.0,
                          help="seconds to wait for each download")
    download.add_argument("--json", action="store_true")
    download.set_defaults(func=cmd_download)

    status = subparsers.add_parser("status", help="show one job")
    status.add_argument("job_id")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    jobs = subparsers.add_parser("jobs", help="list recent jobs")
    jobs.add_argument("--limit", type=int, default=20)
    jobs.add_argument("--json", action="store_true")
    jobs.set_defaults(func=cmd_jobs)

    history = subparsers.add_parser("history", help="list finished downloads")
    history.add_argument("--limit", type=int, default=20)
    history.add_argument("--json", action="store_true")
    history.set_defaults(func=cmd_history)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.log_level:
        logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO))
    else:
        logging.basicConfig(level=logging.WARNING)

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    if args.command == "download":
        # The CLI writes into the same directories, so it must not race a
        # running server over the same job files.
        guard = RuntimeGuard(settings.runtime_lock_path)
        try:
            guard.acquire()
        except RuntimeLockError as exc:
            print(f"{exc}. Stop the server first, or use another --data-dir.",
                  file=sys.stderr)
            return 1
        try:
            return args.func(args, settings)
        except ReclipError as exc:
            print(f"error: {exc.message}", file=sys.stderr)
            return 1
        finally:
            guard.close()

    try:
        return args.func(args, settings)
    except ReclipError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
