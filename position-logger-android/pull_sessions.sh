#!/usr/bin/env bash
# Copy the CSVs from the phone: ./pull_sessions.sh [DIR]. Nothing is deleted from the phone.
# Recordings are personal data, so a DIR inside this repo is refused and the copies are
# readable by the owner only.
set -euo pipefail
umask 077
repo=$(realpath "$(dirname "$0")/..")
dest=$(realpath -m "${1:-$HOME/Documents/CMS50 Manager/positions}")
case "$dest/" in
    "$repo"/*) echo "refusing to put recordings inside the repo: $dest" >&2; exit 1 ;;
esac
mkdir -p "$dest"
# adb -a also copies the phone's file modes, so the files are made private before they
# appear in DIR. Moving them replaces a symlink there instead of writing through it.
tmp=$(mktemp -d "$dest/.pull.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
adb pull -a /sdcard/Android/data/com.cms50.poslogger/files/sessions/. "$tmp"
find "$tmp" -type f -exec chmod 600 {} +
for f in "$tmp"/*.csv; do
    if [ -f "$f" ]; then mv -fT -- "$f" "$dest/${f##*/}"; fi
done
# recordings pulled by earlier versions and since deleted from the phone
find "$dest" -maxdepth 1 -type f -name 'pos_*.csv' -exec chmod 600 {} +
ls -l "$dest"
