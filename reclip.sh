#!/bin/bash
# Local launcher for ReClip. Checks the tools the download engine needs, keeps
# a virtualenv for the Python dependencies and starts the app.
set -e
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"

missing=""
if ! command -v "$PYTHON" &> /dev/null; then
    missing="$missing python3"
fi
if ! command -v ffmpeg &> /dev/null; then
    missing="$missing ffmpeg"
fi

if [ -n "$missing" ]; then
    echo "Missing required tools:$missing"
    echo ""
    if command -v brew &> /dev/null; then
        echo "Install with:  brew install$missing"
    elif command -v apt &> /dev/null; then
        echo "Install with:  sudo apt install$missing"
    else
        echo "Please install:$missing"
    fi
    exit 1
fi

if ! command -v deno &> /dev/null; then
    echo "Note: Deno was not found. YouTube support may be degraded —"
    echo "      yt-dlp needs a JavaScript runtime to solve new challenges."
    echo "      Install it from https://deno.com (or use the Docker image)."
    echo ""
fi

# Set up venv and install Python deps
if [ ! -d "venv" ]; then
    echo "Setting up virtual environment..."
    "$PYTHON" -m venv venv
    ./venv/bin/pip install -q --upgrade pip
    ./venv/bin/pip install -q -r requirements.txt
else
    ./venv/bin/pip install -q -r requirements.txt
fi

# Keep yt-dlp fresh — sites break its extractors frequently, and the usual fix
# is simply updating yt-dlp. Skip with RECLIP_NO_UPDATE=1.
if [ -z "$RECLIP_NO_UPDATE" ]; then
    echo "Updating yt-dlp..."
    ./venv/bin/pip install -q -U "yt-dlp[default]" || \
        echo "  (couldn't update yt-dlp — continuing with the installed version)"
fi

PORT="${RECLIP_PORT:-8899}"
export RECLIP_PORT="$PORT"

echo ""
echo "  ReClip is running at http://localhost:$PORT"
echo ""
exec ./venv/bin/python app.py
