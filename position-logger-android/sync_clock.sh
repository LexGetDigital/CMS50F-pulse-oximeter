#!/usr/bin/env bash
# Give the logger this PC's time over adb. Repeat after every phone restart.
# With several devices attached, set ANDROID_SERIAL.
set -euo pipefail
PKG=com.cms50.poslogger

send() {
    adb shell am broadcast --include-stopped-packages -n "$PKG/.CommandReceiver" -a "$PKG.$1" "${@:2}" \
        </dev/null | tr -d '\r'
}
field() { sed -n "s/.*[ \"]$1=\([^ \"]*\).*/\1/p"; }

# Android suspends apps when the phone lies still for a long time, unless they're exempt.
adb shell dumpsys deviceidle whitelist "+$PKG" >/dev/null

# /proc/uptime is the clock behind elapsedRealtime. Reading it takes a few ms; a broadcast
# takes about a second, so the pair is measured here and sent along.
before=$(date +%s%3N)
uptime=$(adb shell cat /proc/uptime | tr -d '\r' | cut -d' ' -f1)
after=$(date +%s%3N)
elapsed=$((10#${uptime/./} * 10))
reply=$(send SYNC_CLOCK --el pc_epoch_ms $(((before + after) / 2)) --el elapsed_ms "$elapsed")

pc=$(field pc_epoch_ms <<<"$reply")
if ! [[ "$pc" =~ ^[0-9]+$ ]]; then
    echo "sync failed: $reply" >&2
    exit 1
fi
echo "synced: phone app says $(date -d "@$((pc / 1000))" '+%F %T %Z') (uncertainty about $(((after - before) / 2 + 10)) ms)"
[ "$(field doze_exempt <<<"$reply")" = true ] || {
    echo "warning: not exempt from battery optimisation; logging may pause" >&2
    exit 1
}
