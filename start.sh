#!/usr/bin/env bash
# Start script: keep yt-dlp fresh (extractors break every few weeks), then serve.
set -euo pipefail

if [ "${UPDATE_YTDLP:-1}" = "1" ]; then
  echo "[start] updating yt-dlp..."
  pip install --quiet --disable-pip-version-check --upgrade yt-dlp || echo "[start] yt-dlp update failed, using pinned version"
fi

if [ -z "${FFMPEG_PATH:-}" ]; then
  export FFMPEG_PATH="$(python -c 'import imageio_ffmpeg, sys; sys.stdout.write(imageio_ffmpeg.get_ffmpeg_exe())')"
  echo "[start] ffmpeg: ${FFMPEG_PATH}"
fi
if [ -z "${FFPROBE_PATH:-}" ] && command -v ffprobe >/dev/null 2>&1; then
  export FFPROBE_PATH="$(command -v ffprobe)"
fi

exec uvicorn bot:app --host 0.0.0.0 --port "${PORT:-8080}" --workers 1 --timeout-keep-alive 65
