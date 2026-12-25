# Position Logger

A small Android app that records sleep position from a phone strapped to the chest,
to compare with an oximeter recording. It writes one accelerometer reading per
second, screen on or off, and needs no network.

Tested on one phone: Samsung Galaxy Note 4 (SM-N910A, Android 6.0.1). It needs
Android 6.0 or newer; other phones are untested.

## Build and install

Needs a JDK plus `aapt`, `zipalign`, `apksigner`, the android-23 platform and
Android's `dx`. On Debian and Ubuntu, `dx` comes from the `dalvik-exchange` package.
Their `/usr/bin/dx` is OpenDX, an unrelated program.

```sh
./build.sh          # DEXER=/path/to/dx ./build.sh to use another copy
adb install -r build/position-logger.apk
```

The first build creates `debug.keystore`. Keep it: an app signed with a different key
can't be installed over the old one.

## Use

1. With the phone plugged into the PC, run `./sync_clock.sh`. **Repeat it after every
   phone restart.** It also exempts the app from Android's battery optimisation.
2. Unplug the phone. Strap it to the chest, screen outward, top edge toward the head.
3. Tap **START LOGGING**, then switch the screen off with the power button.
4. Afterwards tap **STOP LOGGING**, plug the phone in and run
   `./pull_sessions.sh [DIR]`. The default is `~/Documents/CMS50 Manager/positions`.

CMS50 Manager shows files in that folder next to the oximeter session they overlap,
and exports them for OSCAR.

Recordings are personal data. `pull_sessions.sh` makes them readable by your user
account only. Keep them out of this repo.

## The CSV

`pc_iso_utc,pc_epoch_ms,phone_epoch_ms,elapsed_ms,ax,ay,az,posture,battery_pct`

* **Times:** `pc_*` is the PC's time in UTC, counted from the last sync using the
  phone's uptime (`elapsed_ms`). The phone's own clock (`phone_epoch_ms`) can be wrong.
  If the phone has restarted since the last sync, the `pc_*` columns are blank and the
  file is named from the phone's clock.
* **The oximeter has its own clock,** in local time. Allow for the difference between
  it and the PC before comparing recordings.
* **`ax,ay,az`:** the newest raw reading in m/s², not averaged. Blank if the sensor
  delivered nothing in that second.
* **`posture`:** `BACK`, `LEFT`, `RIGHT`, `STOMACH` or `UPRIGHT`, whichever axis is
  closest to vertical. `UNKNOWN` is head-down. It assumes the placement above. For a
  phone worn screen inward, tick **Screen inward** in CMS50 Manager; for any other
  placement, work it out from the raw values.
* A second the app missed has no row. Data is forced to storage every 10 rows.

## adb commands

`SYNC_CLOCK`, `START`, `STOP` and `STATUS`; only adb can send them:

```sh
adb shell am broadcast -n com.cms50.poslogger/.CommandReceiver -a com.cms50.poslogger.STATUS
```
