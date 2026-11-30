# Optional: transcription

ReClip does not transcribe anything. Upstream's ASR pipeline (PR #61) added a
7,700-line worker service, a second database, GPU images and its own Compose
stack; none of that belongs in a downloader whose whole selling point is two
dependencies and one process.

What is kept is the *capability*, as a script you run yourself, outside the
application:

```bash
./contrib/transcribe/transcribe.py https://example.com/video -o notes.txt
./contrib/transcribe/transcribe.py ~/reclip-downloads/<job_id>.mp4
```

It prefers subtitles the site already publishes (via yt-dlp, exact and instant)
and falls back to local speech recognition only if you install a backend:

```bash
pip install faster-whisper
```

Audio is extracted with ffmpeg and transcribed on your machine; nothing is sent
to a third party.

## Why not in the app

- **Dependency weight.** `faster-whisper` pulls in CTranslate2 and model
  downloads of hundreds of megabytes. That should not be a hard requirement for
  downloading a video.
- **Blast radius.** Transcription is CPU/GPU-bound for minutes per file. Inside
  the web process it would compete with downloads for the same bounded worker
  pool and make the UI stall.
- **One job database.** A second queue with its own state would duplicate the
  scheduling and retention logic that already exists.

If you want this as a service, run it as a separate container pointed at the
downloads volume — it does not need to share ReClip's process, ports or
database.
