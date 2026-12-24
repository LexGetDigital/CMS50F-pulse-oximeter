#!/usr/bin/env bash
# Copy the CSVs from the phone: ./pull_sessions.sh [DIR]. Nothing is deleted from the phone.
# Recordings are personal data, so a DIR inside this repo is refused.
set -euo pipefail
repo=$(realpath "$(dirname "$0")/..")
dest=$(realpath -m "${1:-$HOME/Documents/CMS50 Manager/positions}")
case "$dest/" in
    "$repo"/*) echo "refusing to put recordings inside the repo: $dest" >&2; exit 1 ;;
esac
mkdir -p "$dest"
adb pull -a /sdcard/Android/data/com.cms50.poslogger/files/sessions/. "$dest"
ls -l "$dest"
