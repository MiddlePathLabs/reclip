# Upstream PR integration record

This fork started from `averygan/reclip` at `1d161d1`. All 38 open upstream pull
requests were fetched and read as diffs (`refs/pr/<n>`), not from their titles.
This document records what was taken, what was changed while taking it, and what
was rejected and why.

The guiding constraint from the start: **one download engine, one authoritative
job database, one yt-dlp command builder.** Any PR that added a second job dict,
a second history file, a second subprocess wrapper or a second command builder
was not portable as written, however good its idea.

Legend: **Incorporated** (used as designed), **Modified** (idea kept, code
rewritten or constrained), **Rejected** (not taken), **Superseded** (another PR
covers it).

---

## Phase 1 — foundation

### #69 — media titles and cancellable downloads (`guoshulin1992-prog`)

**Incorporated as the integration base**, together with its prerequisites #66
(progress reporting) and #68 (resumable downloads), which it already contains.
Its module split is what this fork's engine is built on:

| Upstream module | Here | Change |
| --- | --- | --- |
| `job_store.py` (636 lines) | `reclip/store.py` | Trimmed; added `expire`, state-filtered listing, JSON columns decoded on read |
| `job_service.py` (541) | `reclip/service.py` | Rewritten around bounded pools; export formats; thumbnail capture |
| `download_process.py` (249) | `reclip/process.py` | Kept the design (no shell, process group, reader thread, phased deadlines), simplified |
| `download_plan.py` (211) | `reclip/ytdlp.py` + `reclip/plan.py` | Split: argv construction is now separate from format resolution, so there is exactly one builder |
| `progress.py` (91) | `reclip/progress.py` | Kept; added `--progress-template` JSON, error extraction |
| `download_filename.py` (103) | `reclip/filenames.py` | Kept, with a neutral fallback name instead of a CJK one |
| `runtime_guard.py` (86) | `reclip/runtime.py` | Made portable (`flock` is POSIX-only; `msvcrt` on Windows) |

**Rejected from #69:** its `jobs = {}` in-memory dictionary and the legacy
`run_download()` that still wrote to it. #69 kept both alongside the database,
which is exactly the duplicated state that produces bugs; the database is now
the only store.

### #58 — prevent yt-dlp argument injection (`robomello`)

**Incorporated**, inside the single builder rather than at three call sites.
Two layers, both kept:

- `validate_url` requires an http(s) scheme, a host, no control characters and no
  whitespace, which also rejects anything starting with `-`;
- the URL is always the final argv element, after a literal `--`.

**Added beyond the PR:** `--ignore-config` (a `yt-dlp.conf` was a second
injection path), a format-id allowlist, and a bounded integer for
`playlist_index`.

### #79 — argument injection via the url field (`carfeii`)

**Superseded** by #58, which is the same `--` change plus validation. Its commit
message describes the `--batch-file=/etc/passwd` file-read variant well; that
threat is covered by the #58-derived tests.

### #66 / #68 — progress and resumable downloads (`guoshulin1992-prog`)

**Incorporated** transitively: both are ancestors of #69 and are present in the
engine as described above. #66's `static/progress.js` was not taken — the
progress bar lives in the single `index.html` the project has always shipped.

### #84 — Deno and yt-dlp-ejs in the image (`iWeslax83`)

**Incorporated** as written: a multi-stage copy of `/deno` from
`denoland/deno:bin` (no `curl | sh`), and `yt-dlp[default]` so `yt-dlp-ejs` is
present. The entrypoint's `pip install --user -U` now matches the interpreter
ReClip runs yt-dlp with, so an upgrade takes effect.

### #89 — filenames with line breaks (`vinaylp`)

**Incorporated**: whitespace is collapsed first, then control characters are
removed, so a multi-line title no longer produces an invalid
`Content-Disposition` (which made `/api/file` return 500 after a successful
download). Added on top: leading-dot stripping, Windows reserved names, a
UTF-8 byte budget that includes the extension, and a media-extension allowlist.

### #94 — YouTube show URLs (`agammann`) and #85 — playlist fetch recovery (`vinaylp`)

**Incorporated** together in one code path:

- host-scoped playlist detection, so an arbitrary `?list=` on another site no
  longer triggers a playlist probe, plus `/show/<id>` support (#94);
- `i += data.urls.length - 1` after splicing entries, so expanded entries that
  themselves contain `list=` are not re-expanded — this was a genuine
  fan-out amplification bug (#85);
- a failed playlist now produces its own error card instead of silently probing
  the playlist URL as if it were a video (#85).

**Not taken:** #85's Node/`node:vm` test harness. The behaviour is covered by
the Python suite instead of adding a second runtime to CI.

### #95 — prefer H.264 + AAC (`vinaylp`)

**Incorporated**, generalised. Its ranking trick (`(compatible, bitrate)`) is
the core of `plan._compatible_rank`, and its corrected selector chain
(`{id}+bestaudio[ext=m4a]/{id}+bestaudio/{id}/best`) is the reason the default
MP4 plays everywhere. Extended so codec choice is explicit (see #36 below).

### #47 — prefer m4a audio when merging (`jouls0217`)

**Superseded** by #95, which expresses the same preference with a correct
fallback chain. #47's chain drops `format_id` from its alternatives, so on a
source without m4a it can fall back to an audio-only stream and hand back an
audio file named as a video.

### #103 — venv yt-dlp and cancellable Fetch (`dmcycloid`)

**Incorporated**: yt-dlp runs as `sys.executable -m yt_dlp`, so
`requirements.txt` is authoritative and a container upgrade applies. Also
`yt-dlp[default]` and the Deno prerequisite.

**Rejected:** its unbounded `Promise.allSettled` metadata fan-out (a 100-entry
playlist started 100 subprocesses). Replaced with a bounded pool — see Phase 2.

**Deferred to Phase 2:** the frontend run-generation guard.

---

## Phase 2 — features

### #101 — dark theme and persistent history (`thomaslittle`)

**Modified.** The feature was kept, its implementation replaced:

| Taken | Rejected |
| --- | --- |
| History list, `available` computed from disk at read time | `history.json` + `_history_lock` — a second store that corrupts with more than one worker and lives *inside* `downloads/`, where a cleanup pass would delete it |
| `/api/file/<id>` keeps working after a restart | `cache_thumbnail()` and `_is_public_http_url()` — a real SSRF: an unauthenticated caller chose the URL, only a literal-IP host was checked, and redirects were followed |
| `escAttr()` for attribute contexts, and its call sites | client-supplied `thumbnail`/`uploader`/`duration` on `/api/download` |
| Dark theme, `--noindex` to `/robots.txt` | Google Fonts `<link>` (incompatible with the CSP; the UI now uses system fonts) |

History is now a query over the jobs table. Thumbnails come from yt-dlp's own
`--write-thumbnail`, so the cached preview survives an expired CDN URL without
ReClip making any HTTP request of its own.

### #36 — audio format picker, video codec chips, YouTube auth (`LibreArbitre`)

**Modified.** Taken: codec-aware format grouping (one chip per height *and*
codec, compatibility-ranked so the playable one is first) and an audio-format
allowlist. Rejected: the `curl | sh` Deno install (see #84), the `yt-dlp`
master tarball, `sys.stdout.reconfigure`, a Docker/Compose rewrite that pointed
the build at the author's fork, and uploading cookies from the browser to the
server.

### #71 — MKV/MOV exports and Bilibili 412 (`王宇涵`)

**Incorporated** as the model for format handling: an export-format allowlist,
legacy `video`/`audio` aliases so old clients keep working, and a single
base-command prefix.

**Changed:** `--recode-video` was replaced with `--remux-video`. Both containers
carry H.264/AAC, so a container change must be a stream copy, not a re-encode
that costs minutes of CPU and a generation of quality. Its brittle
Dockerfile-string assertions were dropped; the Bilibili 412 message was kept.

### #95 / #47 — see Phase 1.

### #103 — parallel metadata and interpreter consistency

**Incorporated** with the bound it lacked: metadata fetches run through a
4-worker pool, and a run-generation counter stops results from a superseded
Fetch landing in the new list. Interpreter consistency was already done in
Phase 1.

### #83 — progress, cancel, cookies (`lengmodkx`)

**Modified.** Taken: the `cancelled` state and cancel semantics, the audio/filter
fix that treats an omitted `vcodec` as "unknown" rather than "audio-only", and
the `-f` fallback chain.

**Rejected:** the `GET/POST/DELETE /api/cookies` endpoints. An unauthenticated
write of the cookie jar lets anyone replace your sessions, and a plain-text
non-atomic store races a running download. Cookies are configuration only
(`RECLIP_COOKIES_FILE`), validated at startup and refused inside the download
directory. Also rejected: its in-request `Popen`/queue loop (its deadline was
only checked when the queue was empty, so a download that kept printing never
timed out) — #69's runner already does this correctly.

### #104 — fragment concurrency, retries, timeouts (`junior10-afk`)

**Incorporated**: `--continue --part`, `--socket-timeout`, `--fragment-retries`,
`--retries`, `--extractor-retries`, `--concurrent-fragments`, all configurable.

**Rejected:** its resume mechanism, which reuses an `error`-state job when URL
and format match. The key omits `format_id`, so retrying at a different quality
continues into the previous `.part` and yields a corrupt file, and two users
retrying the same URL share one job. Resume here is an explicit per-job action
that re-validates the pinned plan and refuses if the source changed.

### #41 — X/Twitter multi-video posts (`williamtwomey`)

**Incorporated**: one card per entry from a multi-video post, downloaded with
`--playlist-items N`. Its `playlist_index` was a raw client string reaching
argv; here it is coerced to a bounded integer. Its strict per-line
`json.loads` (one non-JSON line failed the whole request) was replaced with the
tolerant parse from `parse_ytdlp_json`.

### #27 — YouTube playlist support (`Ranjesh2002`)

**Rejected.** It removes `--no-playlist` from the *download* command, so a
single-video URL carrying `&list=` downloads the entire playlist into one output
template, with files overwriting each other. It also duplicates the existing
`/api/playlist` expansion mechanism with a different response key. Only its
per-entry `webpage_url` idea was considered; `playlist_index` is the more robust
selector.

### #60 — CLI and agent tool contract (`moamen1358`)

**Modified.** `python -m reclip {info,playlist,download,jobs,history,status}`
with `--json` on every command, built on the *same* `JobService` and database as
the web UI, so CLI downloads appear in the history and are resumable from
either. `download` takes the runtime lock so it cannot race a running server.

**Rejected:** its separate `core.py` engine — a second yt-dlp wrapper with its
own command construction is precisely what this integration forbids — and its
flat `py-modules` packaging, which installs generic top-level names (`core`,
`cli`, `app`) into site-packages.

---

## Phase 3 — production hardening

### #59 — CSRF, API-key auth, rate limiting (`robomello`)

**Modified.** Taken: `hmac.compare_digest` key comparison, and the
`Origin`/`Referer` same-origin check for mutating requests (the right threat
model for a localhost tool: another site POSTing to your instance).

**Fixed, because the PR's versions were broken:**

- its `RECLIP_RATE_LIMIT`/`RECLIP_RATE_WINDOW` were dead — every route passed
  explicit limits, so the env vars did nothing;
- 10 requests/minute on `/api/download` broke "Download All", which fires one
  POST per card;
- `int()` on a malformed env var raised at import, breaking startup;
- rate-limit buckets were never evicted (an IPv6 attacker had unbounded keys);
- API-key mode was unusable from the UI: nothing sent the header, and
  `/api/file/<id>` is a browser navigation that *cannot* send one.

**Added:** the session-cookie exchange (`POST /api/session`) that makes browser
downloads work under a key, plus security headers and a CSP.

### #17 — GHCR image publishing (`Niek`)

**Incorporated** in `.github/workflows/docker-publish.yml`, with three changes:
`IMAGE_NAME` uses `github.repository` so a fork publishes to its own namespace,
a build-only job runs on pull requests (the original built nothing pre-merge),
and BuildKit cache is enabled. Also added `.github/workflows/ci.yml` to run the
test suite and a container smoke test.

### #33 — CircleCI (`igalvadim-debug`)

**Rejected.** A second CI provider for a project with none, which ran no tests
(only `import app`) and duplicated the Docker build. Its one good idea — import
the app in CI to catch route-registration breakage — is covered by the test
suite.

### #3 — hardening (`salmanrajz`)

**Modified.** Taken: the input-boundary checklist (URL scheme allowlist,
`format_id` charset validation, format enum, job-id validation, bounded job
table with TTL purge, never returning `str(e)` to the client).

**Rejected:** its `yt-dlp>=2024.0,<2026.0` cap, which forces a *downgrade* of
the freshest extractor and is the opposite of what the project needs;
`POST /api/cleanup` (unauthenticated destructive endpoint); and a
`startswith()` path-containment check that also accepts `/app/downloads_evil`.
Containment here resolves both sides and compares path components.

### #12 — download cleanup (`nandanosql`)

**Modified.** The policy was kept (age TTL plus an LRU size cap, oldest first)
and reimplemented as `reclip/retention.py` driven by job rows — see below.

**Rejected:** directory-glob deletion, which also deletes in-flight `.part`
files, thumbnails and any sidecar file; `POST /api/cleanup`; a
`GET /api/downloads/stats` enumerating the volume; a one-hour TTL; and running
the sweep inside the request path (dead under gunicorn anyway, since it was in
`__main__`).

**The rule implemented instead:** only a *completed* job's media is ever removed
automatically. Failed, cancelled and interrupted jobs keep their partial files,
because that is what a resume needs. The job row always survives, so history
still lists the download and marks the file removed.

### #13 — real-time progress (`nandanosql`)

**Superseded** by #66/#69's structured progress (JSON via
`--progress-template` instead of scraping `[download] 42.3%`). Its blocking
`for line in process.stdout` loop meant `process.wait(timeout=…)` never fired,
so a hung download blocked the thread forever — the failure #69's deadline
runner fixes.

### #14 — parallel batch downloads (`nandanosql`)

**Modified.** Taken: the batch API shape (`POST /api/batch/download` →
per-URL results, per-job status unchanged) and the intent of bounded
parallelism. Rejected: its module-level `ThreadPoolExecutor` (a second
scheduler next to the per-request threads), its `jobs[batch_id]` pseudo-job
stored in the job dictionary, and dead code in its poll loop. Batches now go
through the same bounded pool as single downloads.

### #20 — GIF export (`ax2bboud`)

**Rejected.** Not in the requested scope, and its duration cap was defeated by
an `ffprobe` failure (`duration = 0.0` disabled the cap) with no `-t` on the
ffmpeg call, so a three-hour video would burn the timeout. The
`postprocess`-then-rename shape it wanted already exists as `_finalize`.

### #24 — yt-dlp floor (`splitwireml`)

**Modified.** A real floor (`yt-dlp[default]>=2025.11.12`) was kept.
**Rejected:** `pip install --upgrade-deps`, which is not a pip flag and, under
`set -e`, aborts first-time setup.

### #25 — optional cookies.txt (`williamtwomey`)

**Superseded** by #83's configuration form. Its own `docker-compose.yml` would
have replaced the existing one and dropped the downloads volume.

### #52 — "access denied" workaround (`mazezen`)

**Modified.** Taken: `--extractor-retries 3 --retries 5`. **Rejected:** a
`YT_DLP_PATH` defaulting to `/opt/homebrew/bin/yt-dlp`, which breaks every
non-Homebrew install, and default-on `--cookies-from-browser brave`, which
fails in a container that has no browser and, on a desktop, makes the server act
as the logged-in user for any caller.

### #1 — serverless path, yt-dlp resolution, cookies (`rakibulism`)

**Modified.** Taken: multi-level yt-dlp resolution (`RECLIP_YTDLP_BIN` → module
of the running interpreter → `which`), a `DOWNLOAD_DIR` override, and
`FileNotFoundError` mapping to a clear message. **Rejected:** the rebrand, a
theme selector, a CDN icon font and shields badge (new third-party requests for
no benefit), duplicated function bodies left by a rebase, and a
`player_client=android` retry that is a 2024-era workaround and can now *cause*
failures.

### #97 — post-download metadata cleaning (`gubi`)

**Rejected.** It executes `../VideoCleaner/clean_single_video.sh` from a sibling
repository that no Dockerfile vendors, so in the documented deployment it always
fails; it also has no timeout and no output check before `os.replace`.

### #73 — TikTok impersonation, live progress, WhatsApp (`SemihMutlu07`)

**Modified — mostly rejected.** Taken: `_ytdlp_error` (return the `ERROR:` line
rather than the last line, which is usually a warning), temp-suffix filtering,
and the correct containment check (`+ os.sep`, which #3 got wrong).

**Rejected:** a whole second download engine for TikTok (5 retries × 300 s,
private state smuggled through the job dict), `/api/status` exposing absolute
server paths, an extra `-j` subprocess in the error path, a hard `curl-cffi`
dependency, `set -euo pipefail` in a script that reads an unset variable (which
breaks it for everyone who has not set it), and README sections documenting two
files that do not exist in the repository.

### #75 — Go rewrite (`azhai`)

**Rejected.** Replaces the Python application with 3,100 lines of Go, a
TypeScript extension and vendored fonts, plus an `AGENTS.md` and `.ai-memory`
tree. It is a different project; its multi-task parallelism idea is covered by
this fork's bounded pools.

### #61 — ASR pipeline (`Smarandii`)

**Rejected from the core; capability kept as an optional add-on.** It adds
~7,700 lines: a second database (920 lines), a worker image, GPU Compose files
and five new dependencies. None of that belongs in a two-dependency downloader.
Transcription is available as `contrib/transcribe/transcribe.py` — a standalone
script, not imported by the app, which prefers published subtitles and falls
back to a locally installed speech model.

### Watermark / browse-only PRs

`#1`, `#33`, `#75` and others above include README badges, translations and
screenshots that were not carried over; documentation here describes what the
code actually does.

---

## Invariants this fork keeps

1. **One engine.** `reclip/ytdlp.py` builds every argv, and `reclip/process.py`
   is the only place a process starts.
2. **One database.** `data/jobs.sqlite3`. No in-memory job dictionary, no
   `history.json`, no sidecar.
3. **One builder.** The URL is validated, then passed last after `--`;
   `--ignore-config` is always set.
4. **Resumable by construction.** Work happens in
   `downloads/.incoming/<job_id>/` and is moved out in one atomic rename only
   when complete; cancellation and failure keep the partial file.
5. **Only completed media is ever swept.** Resumable partials are never deleted.

## Verification

`python -m pytest tests/ -q` — 259 tests: argv safety, format resolution, the
job store, deadlines and cancellation, the HTTP contract, auth/CSRF/rate limits,
the SSRF guard, retention and quotas, the CLI, and end-to-end runs against a
fake yt-dlp that exercises the real subprocess, database and finalising move.
