"""A stand-in for yt-dlp that speaks ReClip's protocol.

It is deliberately a real process: tests that use it exercise argv building,
process spawning, line streaming, progress parsing, the database and the
finalising move for real, and only the network and the actual media are faked.

Behaviour is selected with FAKE_YTDLP_MODE:
  ok       write the file and report success
  fail     emit an ERROR line and exit non-zero
  stall    emit one progress line then block until killed
  partial  leave a .part file and exit non-zero (an interrupted download)
  resume   resume from an existing .part file, reporting the offset
"""

import json
import os
import sys
import time

PROGRESS = "RECLIP_PROGRESS "
POSTPROCESS = "RECLIP_POSTPROCESS "
FINAL = "RECLIP_FINAL "

INFO = {
    "id": "fake0001",
    "extractor_key": "Fake",
    "title": os.environ.get("FAKE_YTDLP_TITLE", "Fake Video"),
    "uploader": "Fake Uploader",
    "duration": 12,
    "formats": [
        {"format_id": "137", "height": 1080, "vcodec": "avc1.640028", "acodec": "none",
         "ext": "mp4", "tbr": 4000, "protocol": "https"},
        {"format_id": "140", "height": None, "vcodec": "none", "acodec": "mp4a.40.2",
         "ext": "m4a", "tbr": 128, "protocol": "https"},
    ],
}


def _emit(prefix, payload):
    sys.stdout.write(prefix + json.dumps(payload) + "\n")
    sys.stdout.flush()


def _arg_value(args, flag):
    if flag in args:
        index = args.index(flag)
        if index + 1 < len(args):
            return args[index + 1]
    return None


def main():
    args = sys.argv[1:]
    dump = os.environ.get("FAKE_YTDLP_ARGV_FILE")
    if dump:
        with open(dump, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(args) + "\n")
    mode = os.environ.get("FAKE_YTDLP_MODE", "ok")
    size = int(os.environ.get("FAKE_YTDLP_BYTES", "2048"))

    if "--dump-single-json" in args:
        if mode == "fail":
            sys.stdout.write("ERROR: Fake probe failure\n")
            return 1
        sys.stdout.write(json.dumps(INFO) + "\n")
        return 0

    template = _arg_value(args, "-o")
    if not template:
        sys.stdout.write("ERROR: no output template\n")
        return 1

    extension = "mp4"
    if "-x" in args:
        extension = _arg_value(args, "--audio-format") or "mp3"
    elif _arg_value(args, "--merge-output-format"):
        extension = _arg_value(args, "--merge-output-format")
    path = template.replace("%(ext)s", extension)

    if "--write-thumbnail" in args:
        with open(path.rsplit(".", 1)[0] + ".jpg", "wb") as handle:
            handle.write(b"\xff\xd8thumbnail\xff\xd9")

    if mode == "fail":
        _emit(PROGRESS, {"status": "downloading", "downloaded_bytes": 10, "total_bytes": size})
        sys.stdout.write("ERROR: Fake download failure\n")
        return 1

    if mode == "stall":
        _emit(PROGRESS, {"status": "downloading", "downloaded_bytes": 1, "total_bytes": size})
        while True:
            time.sleep(0.2)

    if mode == "partial":
        with open(path + ".part", "wb") as handle:
            handle.write(b"\x00" * 16)
        _emit(PROGRESS, {"status": "downloading", "downloaded_bytes": 16, "total_bytes": size})
        sys.stdout.write("ERROR: connection reset\n")
        return 1

    if mode == "slow":
        # A healthy download that outlives a short preparation budget: progress
        # keeps arriving, so it must never be judged by the prepare deadline.
        steps = int(os.environ.get("FAKE_YTDLP_STEPS", "6"))
        delay = float(os.environ.get("FAKE_YTDLP_STEP_DELAY", "0.5"))
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        for step in range(1, steps + 1):
            _emit(PROGRESS, {
                "status": "downloading",
                "downloaded_bytes": size * step // steps,
                "total_bytes": size,
                "speed": 1024.0,
                "eta": 1,
            })
            time.sleep(delay)
        with open(path, "wb") as handle:
            handle.write(b"\x00" * size)
        _emit(PROGRESS, {"status": "finished", "downloaded_bytes": size, "total_bytes": size})
        _emit(FINAL, path)
        return 0

    offset = 0
    if mode == "resume":
        part = path + ".part"
        if os.path.exists(part):
            offset = os.path.getsize(part)
        with open(path + ".part", "ab") as handle:
            handle.write(b"\x00" * size)

        os.replace(part, path)
    else:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"\x00" * size)

    total = size + offset
    for step in range(1, 4):
        _emit(PROGRESS, {
            "status": "downloading",
            "downloaded_bytes": offset + size * step // 3,
            "total_bytes": total,
            "speed": 1024.0,
            "eta": 1,
        })
    _emit(PROGRESS, {"status": "finished", "downloaded_bytes": total, "total_bytes": total})
    _emit(POSTPROCESS, {"status": "started", "postprocessor": "Merger"})
    _emit(FINAL, path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
