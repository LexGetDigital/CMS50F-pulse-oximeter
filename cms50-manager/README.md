# CMS50 Manager

A small downloader and library for Contec CMS50F pulse oximeters. It is a
lightweight replacement for SleepyHead's oximetry import: no CPAP features,
no profiles, just your recordings.

## Supported devices

"CMS50" covers many devices: Contec sells several generations, and they are
also rebadged under other brand names. They don't all use the same protocol.
**Only what's listed as verified has actually been tested.**

| Device | Status |
|---|---|
| **Contec CMS50F** (wrist), reports model `CMS50F`, USB cable with Silicon Labs CP210x (VID `10C4`, PID `EA60`), Windows 11 | ✅ **Verified**: device info, session list, and download of stored sessions (1 sample/s). |
| Other devices using the same command protocol (SleepyHead lists "CMS50F v3.7+, Pulox PO-400/500") | ⚠️ **Untested.** May work if the model sends recordings in the CMS50F format. The app shows a warning for any model other than `CMS50F`. |
| CMS50H / CMS50I | ❌ **Not supported.** They answer the same commands but send recordings in a different format. |
| Older devices with the 19200-baud streaming protocol (SleepyHead lists "CMS50D+ / CMS50E / older CMS50F, Pulox PO-200/300") | ❌ **Not supported.** They won't answer and will look like an oximeter that's switched off. |
| Other brands and protocols (such as ChoiceMMed MD300W1) and Bluetooth models | ❌ Not supported. |

Not yet exercised on any hardware: erasing sessions, setting the clock
(**Set oximeter clock**), and a device holding more than one session. If you
try this with another model, please report what `python -m cms50mgr -v device`
prints.

## Run it

Double-click **`CMS50 Manager.cmd`**. On first run it creates a local Python
environment and installs `pyserial`, which is its only dependency.

1. Switch the oximeter on, so the screen is lit, and plug it in.
2. Click **Read oximeter** to list the sessions stored on the device.
3. Click **Download new**, or select rows and click **Download selected**.
4. Select a session in **Library** to see its chart and stats, then export it.

**Failed recordings.** A downloaded session with less than a minute of
readings is not imported. You get a warning, and the oximeter list marks it
**⚠ failed recording** so **Download new** stops offering it. This happens when
the oximeter stops right after a recording starts (for example, it loses
power): it still reports a full-length session, but almost all of it is blank.
Selecting it and clicking **Download selected** checks it again.

### Reading the chart

* **Yellow bands** on the SpO₂ panel mark desaturation dips (definition below).
  If a dip was followed by a pulse rise, the pulse panel is shaded too, with a
  ▲ at the pulse peak.
* A **purple bar** along the top marks an episode of several dips (definition
  below), with a dashed purple line at the level it's measured from.
* SpO₂ readings **below 90%** are drawn in orange. Dashed lines mark 90% and 80%.
* **Previous dip / Next dip** zoom to each dip with 10 minutes of context, and
  **Next episode** zooms to each multi-dip episode.
  **Drag across the chart to zoom to that stretch of time** (the selection
  shows its start, end and length). Scroll to zoom around the pointer,
  right-drag (or Shift+drag) to pan, and click **Whole night** or double-click
  to zoom back out.
  Hover to see the readings, and the details of a dip under the pointer.

Sessions already in the library are recognised by device ID and start time,
so downloading the same session again does nothing.

## Where the data goes

`Documents\CMS50 Manager\library.db` holds a SQLite database with one row per
session and 1 Hz SpO₂/pulse samples. To use a different file, pass
`--library PATH` or set the `CMS50_LIBRARY` environment variable.

## Exports

* **CSV**: one row per second: `timestamp, elapsed_s, spo2_pct, pulse_bpm`.
  The cells are blank for seconds when the oximeter had no reading (finger out).
* **JSON**: metadata, stats, the list of dips, and `spo2` / `pulse` arrays
  (`null` = no reading).
* **Summary CSV**: one row per session with the headline stats.

## Command line

```
.venv\Scripts\python -m cms50mgr ports          list serial ports
.venv\Scripts\python -m cms50mgr device         show device info and stored sessions
.venv\Scripts\python -m cms50mgr download [N…]  download all new (or numbered) sessions
.venv\Scripts\python -m cms50mgr list           list the library
.venv\Scripts\python -m cms50mgr export [ID…] -o DIR [--format csv|json] [--summary]
.venv\Scripts\python -m cms50mgr delete ID…     remove from the library (not the device)
.venv\Scripts\python -m cms50mgr sync-clock     set the oximeter's clock to this PC
```

Add `-v` to print the raw serial traffic, and `--port COM3` to skip auto-detection.

## Notes

* **How the measures are defined** (all in `cms50mgr/analysis.py`). They are
  approximations for sharing with a clinician, not clinical scores.
  * **Dip (desaturation):** SpO₂ at least 3 points (ODI₃) or 4 points (ODI₄)
    below the baseline for 10 or more consecutive seconds. The baseline is the
    average of the previous 2 minutes of valid readings that weren't part of a
    dip. **ODI** is dips per hour of valid recording.
  * **Followed by a pulse rise:** the highest pulse from the dip's start until
    30 s after it ends is at least 6 bpm above the average pulse in the 30 s
    before the dip. The threshold was chosen so that random moments without
    a dip rarely meet the same test.
  * **Episode:** consecutive dips that start within 10 minutes of each other
    with no recovery in between, where recovery means 30 consecutive valid
    seconds within 1 point of the level before the episode's first dip. The
    episode is measured from that level, so its depth stays right even when
    SpO₂ settles lower between dips. (Each dip's own baseline follows the
    lowered level, so the later dips look shallower on their own.)
  * **Time below 90% / 80%** counts valid seconds only. The **longest
    stretch** is the longest run of consecutive valid seconds below the
    threshold. A second with no reading ends a stretch.
* Some oximeters report no start date (year 0). Those sessions get the
  download time as their start, a note saying so, and are recognised again by
  their content instead of their start time.
* Start times come from the oximeter's clock, so use **Set oximeter clock**
  if they look wrong.
* The protocol notes are in `cms50mgr/protocol.py`. They were worked out from
  SleepyHead's CMS50F v3.7 loader, but this is an independent implementation.

## Tests

```
.venv\Scripts\python -m unittest discover -s tests
```

The tests run against a simulated oximeter, so no device is needed.
