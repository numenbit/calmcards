#!/usr/bin/env bash
set -euo pipefail

if [ -n "${MEDIA_ROOT:-}" ]; then
  mkdir -p "$MEDIA_ROOT"
fi

uv run --no-sync calmcards db create-tables

exec uv run --no-sync gunicorn \
  --bind "${CALMCARDS_BIND:-0.0.0.0:5000}" \
  --workers "${GUNICORN_WORKERS:-1}" \
  --threads "${GUNICORN_THREADS:-4}" \
  --access-logfile - \
  --error-logfile - \
  'src.app:create_app()'
