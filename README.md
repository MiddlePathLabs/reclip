# ReClip

A self-hosted, open-source video and audio downloader with a clean web UI. Paste links from YouTube, TikTok, Instagram, Twitter/X, and 1000+ other sites — download as MP4 or MP3.

![Python](https://img.shields.io/badge/python-3.10+-blue)
![License](https://img.shields.io/badge/license-MIT-green)

![ReClip MP3 Mode](assets/preview-mp3.png)

## Features

- Download videos from 1000+ supported sites (via [yt-dlp](https://github.com/yt-dlp/yt-dlp))
- Export as MP4, MKV, MOV, MP3, M4A — quality/codec chips, with H.264/AAC preferred so files play everywhere
- Bulk downloads — paste multiple URLs at once, automatic URL deduplication
- Multi-video posts (X/Twitter, Reddit galleries) expand into one card per video
- Live progress with speed, cancellation, and **resumable** downloads
- Jobs survive a restart: finished downloads stay available, interrupted ones can be resumed
- Download history with cached thumbnails, plus a light/dark theme
- Command-line interface for scripting and agents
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
2. Choose an export format (MP4, MKV, MOV, MP3, M4A)
3. Click **Fetch** to load video info and thumbnails
4. Select quality/codec if available
5. Click **Download** on individual videos, or **Download All**

Downloads run in the background. The card shows live progress and a **Cancel**
button; a cancelled or interrupted download can be **Resumed** and picks up from
the bytes already on disk.

## Command line

The CLI drives the same engine as the web UI, so anything it downloads shows up
in the history and can be resumed from either place. Every command accepts
`--json` for scripting and agents.

```bash
python -m reclip info "https://example.com/video"        # metadata + quality options
python -m reclip playlist "https://example.com/list"     # expand a playlist
python -m reclip download URL [URL...] --format mkv --quality 1080 --name "My clip"
python -m reclip jobs                                    # recent jobs
python -m reclip history                                 # finished downloads
python -m reclip status <job_id>
```

`download` takes the runtime lock, so it refuses to run while a server is using
the same data directory — stop the server first, or point `RECLIP_DATA_DIR`
somewhere else.

## Authenticated sites (cookies)

Some sites (private videos, age-gated posts, Bilibili) need a session. Export a
Netscape-format `cookies.txt` from your browser and point ReClip at it:

```bash
RECLIP_COOKIES_FILE=/etc/reclip/cookies.txt ./reclip.sh
```

The file is only ever read by yt-dlp: it is never sent to the browser, never
served by the API, and ReClip refuses to start if the path is missing or inside
the download directory. Keep it readable only by the account running ReClip
(`chmod 600`). There is deliberately no upload endpoint — a write API for
credentials is far more dangerous than copying one file into place.

## Exposing it beyond localhost

By default ReClip binds to `127.0.0.1` and has no authentication, because that is
the safe default for a personal tool. If you put it on a network, set a key:

```bash
RECLIP_API_KEY=$(openssl rand -hex 24) RECLIP_HOST=0.0.0.0 ./reclip.sh
```

- API consumers send `X-API-Key: <key>` (or `Authorization: Bearer <key>`).
- The browser exchanges the same key once at `POST /api/session`, which sets an
  `HttpOnly` session cookie. That is what makes `/api/file/<id>` work, because a
  link click cannot send a header.
- `/healthz` and `/robots.txt` stay public so a container orchestrator and a
  crawler can reach them.

With a key configured, ReClip also protects itself against:

- **CSRF** — a mutating `/api/` request whose `Origin`/`Referer` is another site
  is rejected, so a page you visit cannot POST to your instance.
- **SSRF** — a URL that resolves to a loopback, private, link-local or otherwise
  non-global address is refused before yt-dlp sees it, which closes the
  `http://169.254.169.254/` metadata trick. Set
  `RECLIP_ALLOW_PRIVATE_HOSTS=1` if you really do download from your LAN.
- **Rate limiting** — a sliding window per client and method, answering `429`
  with `Retry-After`.
- **Resource exhaustion** — bounded download and metadata pools, a batch cap,
  a request-body cap, and the storage quota below.

## Storage, quotas and retention

Finished media is stored directly in the download directory as
`Video Title [job_id].ext` (the title is sanitized, the job id prevents
collisions, the real media extension is kept); partial downloads live in
`.incoming/<job_id>/` until they finish. Older downloads named `<job_id>.ext`
keep working and are never renamed.

ReClip only ever deletes a **completed** download automatically, and both the
quota and the TTL are **unset by default** — nothing is removed unless you ask
for it. A job that failed, was cancelled, or was interrupted by a restart keeps
its partial file, because that file is what a resume continues from.

Files in the download directory that no job in the database references (your
own media, or files left behind by a lost database) are **never deleted by
default**: the sweeper only reports them (`untracked` in its log output). A
filename alone is never treated as proof of ownership.

| Variable | Default | Purpose |
| --- | --- | --- |
| `RECLIP_MAX_STORAGE_BYTES` | unset | Delete the oldest finished media until under this size (`500MB`, `2G`, …) |
| `RECLIP_RETENTION_HOURS` | unset | Delete finished media older than this |
| `RECLIP_DELETE_UNTRACKED` | `false` | Allow deleting untracked files, and only those the database proves belonged to a deleted job; otherwise they are only reported |
| `RECLIP_SWEEP_INTERVAL` | `300` | Seconds between retention passes |
| `RECLIP_MAX_DOWNLOADS` | `3` | Concurrent downloads |
| `RECLIP_MAX_PROBES` | `4` | Concurrent metadata fetches |

When media is removed by a quota or TTL the job row stays, so the history still
shows what was downloaded and marks the file as removed. `GET /api/storage`
reports what is in use.

## NAS and Docker (Arcane)

ReClip runs as the non-root `reclip` user (UID/GID 1000) and never modifies
permissions recursively — not on the image and not on mounted volumes, so a
NAS bind mount keeps its own ownership. Point the media directory at the NAS
share and keep the job database on a separate local Docker volume:

```yaml
services:
  reclip:
    image: ghcr.io/<owner>/reclip:latest   # or: build: .
    container_name: reclip
    user: "1000:1000"                      # non-root; match the NAS share to this UID/GID
    ports:
      - "8899:8899"
    environment:
      RECLIP_DATA_DIR: /app/data           # SQLite lives on the local volume below
      RECLIP_AUTO_BROWSER_DOWNLOAD: "false"  # downloads stay server-side
      # Leave unset unless you really want automatic deletion:
      # RECLIP_MAX_STORAGE_BYTES: 50G
      # RECLIP_RETENTION_HOURS: 720
      # RECLIP_DELETE_UNTRACKED: "false"   # untracked NAS files are only reported
    volumes:
      - /mnt/NAS/ReClip:/app/downloads     # permanent media library on the NAS
      - reclip-data:/app/data              # job database, separate from the media
    restart: unless-stopped

volumes:
  reclip-data:
```

In [Arcane](https://getarcane.app), create a project from this Compose file
(or paste it into a new stack) and deploy; set the same environment variables
in the UI if you prefer. Make sure the NAS share is writable by UID 1000 on the
NAS itself — the container will not (and must not) chmod it for you.

## Operations

- `GET /healthz` reports dependency availability, active jobs and storage use;
  the Docker image declares a `HEALTHCHECK` against it.
- `SIGTERM`/`SIGINT` stop accepting work, ask running downloads to stop (their
  children are signalled, partial files are kept) and release the data-directory
  lock. Gunicorn runs with `--graceful-timeout 20` to allow for this.
- Images are published to `ghcr.io/<owner>/reclip` on every push to `main` and on
  `v*` tags.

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
- **Bounded work.** Downloads and metadata probes run on fixed-size pools with a
  bounded backlog, so a burst of requests is refused with `429`/`503` instead of
  spawning processes without limit.

## Optional extras

Transcription is not part of the app. See
[contrib/transcribe](contrib/transcribe/README.md) for a standalone script that
uses yt-dlp's subtitles, or a locally installed speech model.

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
| `RECLIP_CONCURRENT_FRAGMENTS` | `4` | Fragments downloaded in parallel |
| `RECLIP_EXTRACTOR_RETRIES` | `3` | yt-dlp extractor retries |
| `RECLIP_COOKIES_FILE` | unset | Netscape `cookies.txt` for authenticated sites |
| `RECLIP_PROXY` | unset | Proxy passed to yt-dlp |
| `RECLIP_WRITE_THUMBNAILS` | `true` | Cache thumbnails for the history list |
| `RECLIP_AUTO_BROWSER_DOWNLOAD` | `false` | Let the web UI auto-save finished downloads to the browser; when `false` only the manual Save button downloads |
| `RECLIP_COOKIE_SECURE` | `false` | Mark the session cookie `Secure` (set it behind HTTPS) |
| `RECLIP_HISTORY_LIMIT` | `100` | Entries returned by the history endpoint |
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
