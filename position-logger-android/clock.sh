# Sourced by sync_clock.sh and pull_sessions.sh: ask the logger for its idea of the PC time
# and compare it with this PC's clock.
PKG=com.cms50.poslogger
MAX_AGE_H=24          # a sync this old or older is stale, like SYNC_MAX_AGE_S in positions.py
MAX_DRIFT_MS=2000     # more than this is reported as drift

send() {
    adb shell am broadcast --include-stopped-packages -n "$PKG/.CommandReceiver" -a "$PKG.$1" "${@:2}" \
        </dev/null | tr -d '\r'
}
field() { sed -n "s/.*[ \"]$1=\([^ \"]*\).*/\1/p"; }

# /proc/uptime is the clock behind elapsedRealtime. Reading it takes a few ms; a broadcast
# takes about a second, so PC time and uptime are paired here.
# Sets pc_ms and elapsed_ms (the same moment on both clocks), rtt_ms and error_ms.
measure() {
    local before uptime after
    before=$(date +%s%3N)
    uptime=$(adb shell cat /proc/uptime </dev/null | tr -d '\r' | cut -d' ' -f1) || return 1
    after=$(date +%s%3N)
    [[ "$uptime" =~ ^[0-9]+\.[0-9][0-9]$ ]] || return 1
    pc_ms=$(((before + after) / 2))
    elapsed_ms=$((10#${uptime/./} * 10))
    rtt_ms=$((after - before))
    error_ms=$((rtt_ms / 2 + 10))
}

# Sets drift_ms from a STATUS reply and the values of measure: positive when the phone's PC
# time is ahead. Fails if the phone's clock isn't synced. Both times in the reply are from the
# same moment, so the time the broadcast took doesn't matter.
measure_drift() {
    local phone_pc phone_elapsed
    phone_pc=$(field pc_epoch_ms <<<"$1")
    phone_elapsed=$(field elapsed_ms <<<"$1")
    [[ "$phone_pc" =~ ^[0-9]+$ && "$phone_elapsed" =~ ^[0-9]+$ ]] || return 1
    drift_ms=$((phone_pc + elapsed_ms - phone_elapsed - pc_ms))
}

# "1.234 s ahead of"
drift_text() {
    local side="ahead of" ms=$drift_ms
    if ((ms < 0)); then side=behind ms=$((-ms)); fi
    printf '%d.%03d s %s' $((ms / 1000)) $((ms % 1000)) "$side"
}

# Whole hours since the last sync, from a STATUS reply. Empty if the installed app is an
# earlier version, which doesn't report it.
sync_age_h() {
    local age
    age=$(field sync_age_ms <<<"$1")
    if [[ "$age" =~ ^[0-9]+$ ]]; then echo $((age / 3600000)); fi
}

# Warn if drift_ms is over the limit. The shift is added to the position times, so it has
# the opposite sign.
warn_drift() {
    ((drift_ms > MAX_DRIFT_MS || drift_ms < -MAX_DRIFT_MS)) || return 0
    local half=500
    if ((drift_ms < 0)); then half=-500; fi
    echo "warning: the phone's clock has drifted since its last sync. For recordings made in between," \
         "try Shift position by in CMS50 Manager, from 0 to $((-(drift_ms + half) / 1000)) s" >&2
}
