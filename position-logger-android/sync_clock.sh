#!/usr/bin/env bash
# Give the logger this PC's time over adb, and report how far its clock had drifted since the
# last sync. Repeat before every recording, and after every phone restart.
# With several devices attached, set ANDROID_SERIAL.
set -euo pipefail
source "$(dirname "$(realpath "$0")")/clock.sh"

# Android suspends apps when the phone lies still for a long time, unless they're exempt.
adb shell dumpsys deviceidle whitelist "+$PKG" >/dev/null

status=$(send STATUS) || status=""      # the drift is only for information: sync regardless
measure || { echo "sync failed: can't read the phone's uptime" >&2; exit 1; }
if measure_drift "$status"; then
    age=$(sync_age_h "$status")
    echo "before this sync: the phone's clock was $(drift_text) this PC's" \
         "(uncertainty about $error_ms ms${age:+; last synced $age h ago})"
    warn_drift
elif [ "$(field pc_epoch_ms <<<"$status")" = unsynced ]; then
    echo "before this sync: no drift to report, because the phone has restarted since its last sync, if any"
else
    echo "before this sync: couldn't read the phone's clock"
fi

reply=$(send SYNC_CLOCK --el pc_epoch_ms "$pc_ms" --el elapsed_ms "$elapsed_ms")
pc=$(field pc_epoch_ms <<<"$reply")
if ! [[ "$pc" =~ ^[0-9]+$ ]]; then
    echo "sync failed: $reply" >&2
    exit 1
fi
echo "synced: phone app says $(date -d "@$((pc / 1000))" '+%F %T %Z') (round trip $rtt_ms ms, uncertainty about $error_ms ms)"
[ "$(field doze_exempt <<<"$reply")" = true ] || {
    echo "warning: not exempt from battery optimisation; logging may pause" >&2
    exit 1
}
