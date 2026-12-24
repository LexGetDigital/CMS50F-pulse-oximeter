# CMS50 Manager

Tools for downloading, keeping, and reporting overnight SpO₂/pulse recordings
from a Contec CMS50F wrist pulse oximeter. A typical use is collecting a few
weeks of overnight sessions for a sleep evaluation, then giving the clinician
a clear summary. The summary covers time below 90% and 80%, dips,
averages, and similar measures.

The app is **CMS50 Manager**, in [`cms50-manager/`](cms50-manager/README.md).
It runs on Windows and Linux and needs Python 3.10 or newer.

![CMS50 Manager showing a synthetic overnight SpO2 and pulse recording](docs/screenshot.png)

## Supported devices

**Verified only on a Contec CMS50F** (wrist model, CP210x USB cable,
Windows 11 and Linux). Other CMS50 variants use different protocols, so they are
untested or unsupported. See the table in
[`cms50-manager/README.md`](cms50-manager/README.md#supported-devices).

## Daily routine

1. After a night's recording, plug the oximeter's USB cable in and **switch the
   oximeter on** so the screen is lit.
2. Double-click `cms50-manager\CMS50 Manager.cmd`.
3. Click **Read oximeter**, then **Download new**.
4. Check the recording in the Library (chart and stats). Optionally give it a
   name, or add notes such as "slept on back" or "woke at 3am".

Things learned about the device:

* **COM3 (or `/dev/ttyUSB0` on Linux) appears whenever the cable is plugged in**, even if
  the oximeter is off. The USB chip is powered by the cable. The oximeter only
  answers while it's switched on.
* **Sessions survive power-off and downloading.** They stay on the device until
  a new recording replaces them. In testing it held one session at a time, so
  **download before you record the next night.**
* Start times come from the oximeter's clock. Use **Set oximeter clock** if
  they look wrong.

When you have enough recordings, click **Doctor report…** and copy the text.

## Your data

* Library: `Documents\CMS50 Manager\library.db` (SQLite, one row per session,
  one SpO₂/pulse reading per second). Back this file up.
* Exports: wherever you choose. CSV has one row per second, and the cells are
  blank where the oximeter had no reading.

See [`cms50-manager/README.md`](cms50-manager/README.md) for the full app
documentation, including command-line usage.

## Status and next steps

* ✅ Download, library, chart with marked dips, exports, and a plain-text
  **doctor report**. Downloading is verified on the real device.
* 🔍 Sleep stages from Google Health (Fitbit), to line up with the oximetry:
  feasibility notes in [`docs/google-health-sleep.md`](docs/google-health-sleep.md).
* Ideas: erase sessions from the device after download; a single-file .exe.

The protocol was worked out from [SleepyHead](https://gitlab.com/sleepyhead/sleepyhead-code)
and its successor [OSCAR](https://gitlab.com/CrimsonNape/OSCAR-code). No code was copied from them.

> The statistics are for sharing with a clinician. They are not a diagnosis.

## License

MIT — see [`LICENSE`](LICENSE).
