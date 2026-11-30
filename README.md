# ReClip

A self-hosted, open-source video and audio downloader with a clean web UI. Paste links from YouTube, TikTok, Instagram, Twitter/X, and 1000+ other sites — download as MP4 or MP3.

![Python](https://img.shields.io/badge/python-3.10+-blue)
![License](https://img.shields.io/badge/license-MIT-green)

![ReClip MP3 Mode](assets/preview-mp3.png)

## Features

- Download videos from 1000+ supported sites (via [yt-dlp](https://github.com/yt-dlp/yt-dlp))
- MP4 video or MP3 audio extraction
- Quality/resolution picker that prefers H.264/AAC so files play everywhere
- Bulk downloads — paste multiple URLs at once, automatic URL deduplication
- Live progress with speed, cancellation, and **resumable** downloads
- Jobs survive a restart: finished downloads stay available, interrupted ones can be resumed
- Clean, responsive UI — no frameworks, no build step

## Quick Start

```bash
brew install yt-dlp ffmpeg deno    # or: apt install ffmpeg, then pip install -r requirements.txt
git clone https://github.com/averygan/reclip.git
cd reclip
./reclip.sh
```

Open **http://localhost:8899**.

Or with Docker:

```bash
docker compose up -d
```

## Usage

1. Paste one or more video URLs into the input box
2. Choose **MP4** (video) or **MP3** (audio)
3. Click **Fetch** to load video info and thumbnails
4. Select quality/resolution if available
5. Click **Download** on individual videos, or **Download All**

Downloads run in the background. The card shows live progress and a **Cancel**
button; a cancelled or interrupted download can be **Resumed** and picks up from
the bytes already on disk.

## How it works

```
templates/index.html  ──►  /api/*  ──►  JobService  ──►  SQLite (data/jobs.sqlite3)
                                            │
                                            ├─► ytdlp.py    (the only command builder)
                                            ├─► process.py  (the only subprocess runner)
                                            └─► plan.py     (format resolution, pinned)
```

- **One command builder.** Every yt-dlp invocation is built in `reclip/ytdlp.py`. The
  URL is validated to be http(s) and is always passed after a `--` terminator, so a
  caller cannot smuggle a yt-dlp option (such as `--exec`) through it. `--ignore-config`
  is always set so a stray `yt-dlp.conf` cannot inject options either.
- **One job database.** `data/jobs.sqlite3` is the only source of truth. There is no
  in-memory job dictionary to fall out of sync with it.
- **Resumable.** Each job downloads into `downloads/.incoming/<job_id>/` and is moved
  into `downloads/<job_id>.<ext>` in one atomic rename only when it is complete.
  Cancelling or failing leaves the partial file in place deliberately, so a resume can
  continue it. yt-dlp is started with `--continue --part` for exactly that reason.
- **Bounded children.** A download is stopped by phase-aware deadlines (prepare, idle,
  processing, hard ceiling) rather than one wall-clock limit, and stopping signals the
  whole process group so ffmpeg dies with yt-dlp.

## Configuration

All settings are environment variables.

| Variable | Default | Purpose |
| --- | --- | --- |
| `RECLIP_DOWNLOAD_DIR` | `./downloads` | Where finished media is written |
| `RECLIP_DATA_DIR` | `./data` | Job database and runtime lock |
| `RECLIP_HOST` / `RECLIP_PORT` | `127.0.0.1` / `8899` | Listen address |
| `RECLIP_PREPARE_TIMEOUT` | `120` | Seconds allowed for the pre-download phase |
| `RECLIP_IDLE_TIMEOUT` | `300` | Seconds a transfer may stall before it is stopped |
| `RECLIP_PROCESS_TIMEOUT` | `1800` | Seconds allowed for ffmpeg/merge work |
| `RECLIP_ATTEMPT_TIMEOUT` | `14400` | Hard ceiling for one download attempt |
| `RECLIP_SOCKET_TIMEOUT` | `30` | yt-dlp network socket timeout |
| `RECLIP_HTTP_RETRIES` | `5` | yt-dlp per-request retries |
| `RECLIP_FRAGMENT_RETRIES` | `10` | yt-dlp fragment retries |
| `RECLIP_EXTRACTOR_RETRIES` | `3` | yt-dlp extractor retries |
| `RECLIP_YTDLP_BIN` | unset | Use a specific yt-dlp executable |
| `RECLIP_NO_UPDATE` | unset | Skip the yt-dlp upgrade in the launcher/container |
| `RECLIP_LOG_LEVEL` | `INFO` | Log verbosity |

## Supported Sites

Anything [yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md), including:

YouTube, TikTok, Instagram, Twitter/X, Reddit, Facebook, Vimeo, Twitch, Dailymotion, SoundCloud, Loom, Streamable, Pinterest, Tumblr, Threads, LinkedIn, and many more.

## Stack

- **Backend:** Python + Flask
- **Frontend:** Vanilla HTML/CSS/JS (single file, no build step)
- **Download engine:** [yt-dlp](https://github.com/yt-dlp/yt-dlp) + [ffmpeg](https://ffmpeg.org/) (+ [Deno](https://deno.com) for YouTube's JS challenges)
- **State:** SQLite (bundled with Python)
- **Dependencies:** Flask and yt-dlp — nothing else

## Development

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest tests/ -q
```

## Disclaimer

This tool is intended for personal use only. Please respect copyright laws and the terms of service of the platforms you download from. The developers are not responsible for any misuse of this tool.

## License

[MIT](LICENSE)
