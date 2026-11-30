# Deno is the JavaScript runtime yt-dlp needs to solve YouTube challenges.
# Taking the binary from the official image avoids piping a remote installer
# into a shell.
FROM denoland/deno:bin AS deno

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RECLIP_DOWNLOAD_DIR=/app/downloads \
    RECLIP_DATA_DIR=/app/data \
    RECLIP_HOST=0.0.0.0

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn

COPY . .

# Belt and braces for a Windows checkout: .gitattributes keeps these LF in git,
# but an existing working tree may still have CRLF, which breaks /bin/sh with
# "Syntax error: end of file unexpected".
RUN sed -i 's/\r$//' /app/docker-entrypoint.sh /app/reclip.sh

# Non-root execution as UID/GID 1000. Permissions are set on the app and the
# two data directories only — never recursively, and never on a mounted
# volume: a bind-mounted NAS share at /app/downloads keeps its own ownership,
# so align the share with UID 1000 on the NAS itself.
RUN useradd -m -u 1000 reclip && \
    mkdir -p /app/downloads /app/data && \
    chown reclip:reclip /app /app/downloads /app/data
USER reclip

# Put the reclip user's --user installs first so startup yt-dlp updates take
# effect, matching the interpreter ReClip runs yt-dlp with.
ENV PATH=/home/reclip/.local/bin:$PATH

EXPOSE 8899

# Uses the interpreter already in the image rather than adding curl/wget.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8899/healthz', timeout=3).status == 200 else 1)"

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
# One worker: jobs are driven by threads inside a single process, and the data
# directory is locked to exactly one process. The timeout must exceed the
# longest metadata probe so a slow extractor cannot get the worker killed.
CMD ["gunicorn", "-b", "0.0.0.0:8899", "-w", "1", "--threads", "8", "--timeout", "300", "--graceful-timeout", "20", "--access-logfile", "-", "app:app"]
