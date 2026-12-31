#!/usr/bin/env bash
# What agy's shell can use to handle files, pictures and videos. Same for both
# images. Python packages go to the system python (`python3` in SCRUBBED_ENV's
# PATH), never into /app/.venv, which chats can't read.
set -euo pipefail

apt-get update -qq
apt-get install -y -qq --no-install-recommends ffmpeg poppler-utils fonts-noto-core
rm -rf /var/lib/apt/lists/*

/usr/local/bin/python3 -m pip install -q --no-cache-dir --root-user-action=ignore \
  "yt-dlp[default]" pillow matplotlib pypdf openpyxl python-docx

# YouTube needs a JavaScript runtime; yt-dlp only looks for deno by itself.
echo "--js-runtimes node" > /etc/yt-dlp.conf

yt-dlp --version
ffmpeg -version | head -1
pdftotext -v 2>&1 | head -1
