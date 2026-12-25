#!/usr/bin/env bash
# Copy the CSVs from the phone: ./pull_sessions.sh [DIR]. Nothing is deleted from the phone.
# Recordings are personal data, so a DIR inside this repo is refused and the copies are
# readable by the owner only.
# Afterwards the phone's clock is compared with this PC's, so pull before you sync again.
set -euo pipefail
source "$(dirname "$(realpath "$0")")/clock.sh"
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

# Only a report: the files are already copied, so nothing here makes the script fail.
check_clock() {
    local status age uptime synced
    status=$(send STATUS 2>/dev/null) || return 1
    if [ "$(field pc_epoch_ms <<<"$status")" = unsynced ]; then
        echo "warning: the phone's clock isn't synced. Recordings made since the phone restarted have no" \
             "PC times. Run sync_clock.sh before the next one" >&2
        return 0
    fi
    measure 2>/dev/null && measure_drift "$status" || return 1
    age=$(sync_age_h "$status")
    synced="time of the last sync unknown"
    if [ -n "$age" ]; then synced="last synced $age h ago"; fi
    echo "phone clock: $(drift_text) this PC's (uncertainty about $error_ms ms), $synced"
    warn_drift
    uptime=$(($(field elapsed_ms <<<"$status") / 3600000))
    if [ -n "$age" ] && ((age >= MAX_AGE_H)); then
        echo "warning: the last clock sync is $age h old. Run sync_clock.sh before the next recording" >&2
    elif [ -z "$age" ] && ((uptime >= MAX_AGE_H)); then     # a sync doesn't outlast a restart
        echo "warning: the last clock sync may be up to $uptime h old; the installed app doesn't say." \
             "Run sync_clock.sh before the next recording, and update the app" >&2
    fi
}
check_clock || echo "warning: couldn't check the phone's clock" >&2
