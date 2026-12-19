# CMS50F Pulse Oximeter Workspace

Tools for downloading, keeping, and reporting overnight SpO₂/pulse recordings
from a Contec CMS50F wrist pulse oximeter. A typical use is collecting a few
weeks of overnight sessions for a sleep evaluation, then giving the clinician
a clear summary. The summary covers dips below 90% and 80%, how long they
lasted, averages, and similar measures.

## What's here

| Path | What it is |
|---|---|
| `cms50-manager/` | **The app.** CMS50 Manager downloads sessions from the oximeter into a local library, charts them, and exports CSV/JSON. Start here. |
| `sleepyhead/` | Reference only: a clone of the old SleepyHead source, with small build patches. The oximeter protocol was worked out from it. |
| `build_sleepyhead/`, `SleepyHead-dist/`, `deps/` | Reference only: the SleepyHead build and its zlib dependency. Kept for comparison; not needed by the app. |
| `exports/` | A (header-only) CSV export that SleepyHead produced. This is why the app was written. |

## Supported devices

**Verified only on a Contec CMS50F** (wrist model, CP210x USB cable,
Windows 11). Other CMS50 variants use different protocols, so they are
untested or unsupported. See the table in
[`cms50-manager/README.md`](cms50-manager/README.md#supported-devices).

## Daily routine

1. After a night's recording, plug the oximeter's USB cable in and **switch the
   oximeter on** so the screen is lit.
2. Double-click `cms50-manager\CMS50 Manager.cmd`.
3. Click **Read oximeter**, then **Download new**.
4. Check the session in the Library (chart and stats). Optionally give it a
   name, or add notes such as "slept on back" or "woke at 3am".

Things learned about the device:

* **COM3 shows in Device Manager whenever the cable is plugged in**, even if
  the oximeter is off. The USB chip is powered by the cable. The oximeter only
  answers while it's switched on.
* **Sessions survive power-off and downloading.** They stay on the device until
  a new recording replaces them. In testing it held one session at a time, so
  **download before you record the next night.**
* Start times come from the oximeter's clock. Use **Set oximeter clock** if
  they look wrong.

## Your data

* Library: `Documents\CMS50 Manager\library.db` (SQLite, one row per session,
  one SpO₂/pulse reading per second). Back this file up.
* Exports: wherever you choose. CSV has one row per second, and the cells are
  blank where the oximeter had no reading.

See [`cms50-manager/README.md`](cms50-manager/README.md) for the full app
documentation, including command-line usage.

## Status and next steps

* ✅ Download, library, charts, CSV/JSON export, and summary CSV. Verified on
  the real device.
* ✅ Desaturation dips (ODI₃/ODI₄) highlighted on the chart, pulse rises after
  dips, and time and longest stretch below 90% / 80%.
* ⏳ A **doctor report**: a block of plain text listing the sessions, with time
  and longest stretch below 90% / 80%, nadir, averages, desaturation index, and
  so on. The measures exist; the text layout doesn't yet.
* 🔍 Sleep stages from Google Health (Fitbit), to line up with the oximetry:
  feasibility notes in [`docs/google-health-sleep.md`](docs/google-health-sleep.md).
* Ideas: erase sessions from the device after download; a single-file .exe.

> The statistics are for sharing with a clinician. They are not a diagnosis.
