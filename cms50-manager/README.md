# CMS50 Manager

A small downloader and library for Contec CMS50F pulse oximeters. It is a
lightweight replacement for SleepyHead's oximetry import: no CPAP features,
no profiles, just your recordings.

![CMS50 Manager showing a synthetic overnight SpO2 and pulse recording](../docs/screenshot.png)

## Supported devices

"CMS50" covers many devices: Contec sells several generations, and they are
also rebadged under other brand names. They don't all use the same protocol.
**Only what's listed as verified has actually been tested.**

| Device | Status |
|---|---|
| **Contec CMS50F** (wrist), reports model `CMS50F`, USB cable with Silicon Labs CP210x (VID `10C4`, PID `EA60`), Windows 11 & Linux | ✅ **Verified**: device info, session list, and download of stored sessions (1 sample/s). |
| Other devices using the same command protocol (SleepyHead lists "CMS50F v3.7+, Pulox PO-400/500") | ⚠️ **Untested.** May work if the model sends recordings in the CMS50F format. The app shows a warning for any model other than `CMS50F`. |
| CMS50H / CMS50I | ❌ **Not supported.** They answer the same commands but send recordings in a different format. |
| Older devices with the 19200-baud streaming protocol (SleepyHead lists "CMS50D+ / CMS50E / older CMS50F, Pulox PO-200/300") | ❌ **Not supported.** They won't answer and will look like an oximeter that's switched off. |
| Other brands and protocols (such as ChoiceMMed MD300W1) and Bluetooth models | ❌ Not supported. |

Not yet exercised on any hardware: erasing sessions, setting the clock
(**Set oximeter clock**), and a device holding more than one session. If you
try this with another model, please report what `python -m cms50mgr -v device`
prints.

## Run it

**Windows:** Double-click **`CMS50 Manager.cmd`**. On first run it creates a local Python
environment and installs `pyserial`, which is its only dependency.

**Linux:** The kernel's built-in `cp210x` driver handles the Silicon Labs USB-to-UART
bridge (`10c4:ea60`) automatically and exposes it as `/dev/ttyUSB0` — no extra driver
install is needed.

1. Grant serial-port access to your user (either add yourself to the `dialout` group and
   re-login, or install a scoped udev rule for `10c4:ea60`):
   ```bash
   echo 'SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", MODE="0660", GROUP="plugdev", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/99-cms50f.rules
   sudo udevadm control --reload-rules && sudo udevadm trigger -s tty
   ```
2. Install Tk if you want the desktop GUI (`sudo apt install python3-tk` on Debian/Ubuntu).
3. Create a virtual environment and launch:
   ```bash
   cd cms50-manager
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   .venv/bin/python -m cms50mgr
   ```

Once the window is open:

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

### Is the oximeter's clock right?

The app can set the oximeter's clock but knows no command that reads it, so it can't measure the
difference. After **Read oximeter** and **Download new**, a yellow bar appears when there is a
reason to set the clock:

* **Ahead:** a recording starts or ends at least 3 seconds in the future. The clock is ahead by
  at least the time shown. An end in the future can also come from a recording that is still
  running or was cut off, because the oximeter then reports a wrong length.
* **Behind:** a recording made after the app set the clock has an earlier start time. The clock
  may have been reset.
* **Overdue:** this app set the clock more than 7 days ago, or never did.

**No bar doesn't mean the clock is exact.** A few seconds' drift usually can't be seen from the
recordings. **Sync oximeter clock** in the bar sets the clock at once, without asking again.
It writes only to the oximeter the bar is about: the bar disappears when you select another port,
and nothing is written if the connected oximeter or its recordings have changed since the reading.
Check the result on the oximeter, because the app can't. Recordings made before keep their old
start times. `device` and `download` on the command line print the same warning.

### Reading the chart

* **Yellow bands** on the SpO₂ panel mark dips (definition below), pale for 3
  points and stronger for 4 or more. Zoomed in, each shows its baseline as a
  dashed line and its lowest reading.
* A **▼** on the pulse panel marks a pulse rise after a dip.
* SpO₂ readings **below 90%** are orange. Dashed lines mark 90% and 80%.
* **Grey bands** are times without a reading.
* **Previous dip / Next dip** zoom to each dip with 10 minutes of context. Click
  a dip for its details, and hover to read the values.
* **Drag across the chart to zoom to that stretch of time.** Scroll to zoom
  around the pointer, right-drag (or Shift+drag) to pan, and click **Whole
  night** or double-click to zoom back out.

Sessions already in the library are recognised by device ID and start time,
so downloading the same session again does nothing.

### Sleep position

Recordings from the [Position Logger](../position-logger-android/README.md) are
shown with the session they overlap. Put the CSV files in a `positions` folder
next to `library.db` (where `pull_sessions.sh` saves them). The one with a
posture for the most seconds of the session is paired automatically, if it covers at
least 10 minutes in total (half of a short session). For any other file, click
**Choose position file…**; **Match by time** goes back to automatic.

* **The strip under the pulse panel** shows the posture on the same time axis as
  the charts. It's blank where there is no position reading.
* **The table** gives the oximetry per posture. A dip counts toward the posture
  at the second it starts. ODI is per hour of usable readings in that posture and
  is left out below one hour. With few dips, a dip close to a change of posture
  can alter the comparison, so look at the counts in brackets too.
* **Shift position by** adds seconds to the position times. The logger uses the
  PC's clock and the oximeter its own, so they can differ. Line up a clear event
  that both recorded.
* **A warning about the phone's clock** appears if the file shows that it was synced 24 hours
  before or longer, was found more than 2 seconds off by a sync during the recording, or wasn't
  synced for part of it. Files from version 0.1 of the logger don't say when the clock was
  synced. For those, the warning appears if the phone had been running for 24 hours or longer.
* A session that starts in the hour repeated when the clocks go back in autumn could
  belong to either of the two hours. The one with more position readings is used, or
  the earlier one if they are equal.
* **Screen inward (flip chest mount)** corrects a recording made with the screen
  against the chest, top edge still toward the head: it swaps LEFT with RIGHT and BACK
  with STOMACH. Earlier versions swapped only LEFT and RIGHT. Sessions saved with that
  switch on now get the full correction.

The file, shift and flip are remembered per session.

**Export for OSCAR (SomnoPose CSV)** writes the whole position recording to the
`exports` folder next to `library.db`. In OSCAR-SQL, use **Data > Import Somnopose
Data**. The columns are `Timestamp,Orientation,Inclination`: seconds since
2001-01-01 UTC, then degrees as [SomnoPose defines
them](http://www.proximalbox.com/somnopose/help/export.html) (orientation 0 face up,
positive right, negative left; inclination 0 upright, 90 lying). The shift and flip
are applied, so the times follow the oximeter's clock. On Linux and macOS only your
user account can read the file. OSCAR recognises a recording
by its first second: after changing only the flip it skips the file as already
imported, and after changing the shift it adds a second copy. Remove the earlier
import first.

### Copilot

**Copilot ▸** opens a side panel where you can ask a language model about your
recordings. It works with any OpenAI-compatible server that supports **tool calling**.
The default address is a server on your own computer, `http://localhost:1234/v1` (LM
Studio). Others are Ollama (`http://localhost:11434/v1`), a server on your network such
as `http://server.local:8000/v1`, OpenRouter (`https://openrouter.ai/api/v1`) and OpenAI
(`https://api.openai.com/v1`).

1. Click **Copilot Settings…**, enter the address, and an API key if the server needs one.
2. Click **Test Connection / Fetch Models**, choose a model, and **Save**. This checks the
   address and lists the models. It doesn't check that the model supports tool calling, and
   some servers list models without checking the key.
3. Ask a question, or use a button: **Analyze worst dip**, **Back vs Side comparison**,
   **Summarize visible window** or **Draft doctor brief**. The buttons use the session on the
   chart and, if you zoomed in, the visible stretch. The brief covers every session selected
   in the library.

* **Times in the answers are links.** Click one to see the 5 minutes on either side of it on
  the chart, with that second marked. A time outside the recording isn't a link.
* The model looks things up with the [read-only tools](#ai-assistants-and-scripts), in at
  most 6 rounds per question. Below each answer you see which tools it used. An answer
  without any lookup carries a warning.
* **Cancel** closes the connection to the server. The rest of the window keeps working while
  the model thinks.
* **Privacy:** the server receives what the model looks up, including session names and notes.
  With a model on your own computer nothing leaves it. The panel shows where the server is and
  warns if it's on the internet.
* **Encryption:** plain `http://` works only for this computer and your local network: private
  and link-local addresses, `.local` names and names without a dot. A name must also lead to such an
  address: that is checked on every connection, before anything is sent. On the network the panel
  notes that the connection isn't encrypted. Any other address must start with `https://`.
* **Changing the server** cancels a running question and starts a new conversation. The new
  address doesn't receive the earlier questions and answers.
* **The answers can be wrong.** Check figures against the chart. The Copilot is meant for
  exploring your data and preparing a doctor's visit, not for a diagnosis or treatment.
* The settings are in `copilot.json` next to `library.db`, with the API key in plain text. On
  Linux and macOS only you can read the file. To keep the key out of it, leave the field empty,
  set `CMS50_COPILOT_API_KEY` or `OMLX_API_KEY` in the environment, and tick **If empty, send
  this server the key from the environment**. Conversations aren't saved.
* A key, and the permission to use the one from the environment, belong to one server (scheme,
  host and port). Entering another server clears both.

## Where the data goes

`Documents\CMS50 Manager\library.db` holds a SQLite database with one row per
session and 1 Hz SpO₂/pulse samples. To use a different file, pass
`--library PATH` or set the `CMS50_LIBRARY` environment variable.

## Exports

* **CSV**: one row per second: `timestamp, elapsed_s, spo2_pct, pulse_bpm`.
  The cells are blank for seconds when the oximeter had no reading (finger out).
* **JSON**: metadata, stats, the list of dips, and `spo2` / `pulse` arrays
  (`null` = no reading).
* **Summary CSV**: one row per session with every statistic.
* **Doctor report**: a plain-text summary to paste into a message to a
  clinician: totals over all recordings, then each recording, then how it was
  measured. Session names and notes are left out. It covers all recordings
  unless you select two or more.

## Command line

```
.venv\Scripts\python -m cms50mgr ports          list serial ports
.venv\Scripts\python -m cms50mgr device         show device info and stored sessions
.venv\Scripts\python -m cms50mgr download [N…]  download all new (or numbered) sessions
.venv\Scripts\python -m cms50mgr list           list the library
.venv\Scripts\python -m cms50mgr export [ID…] -o DIR [--format csv|json] [--summary]
.venv\Scripts\python -m cms50mgr report [ID…]    print the doctor report
.venv\Scripts\python -m cms50mgr delete ID…     remove from the library (not the device)
.venv\Scripts\python -m cms50mgr sync-clock     set the oximeter's clock to this PC
.venv\Scripts\python -m cms50mgr query ...      read-only JSON queries
.venv\Scripts\python -m cms50mgr mcp            MCP server for AI assistants
```

Add `-v` to print the raw serial traffic, and `--port COM3` (or `--port /dev/ttyUSB0` on Linux) to skip auto-detection. On Linux, replace `.venv\Scripts\python` with `.venv/bin/python`.

`query` and `mcp` are described in the next section.

## AI assistants and scripts

Seven read-only tools answer questions about the library. An AI assistant can use
them through the MCP server, and scripts through the `query` command. Both give the
same JSON, with the same numbers as the window.

| Tool | Returns |
|---|---|
| `list_sessions` | sessions with ids and headline figures, optionally between two dates |
| `get_session_summary` | metadata, statistics and main figures per posture of one session |
| `get_posture_correlation` | time, SpO₂, dips, ODI and pulse per posture |
| `get_desat_events` | dips with time, depth, lowest reading and posture; if there are more than `limit`, the deepest |
| `slice_waveform` | second-by-second readings of a stretch, at most 600 rows per call |
| `compare_sessions` | several sessions side by side, also per posture |
| `generate_doctor_brief` | a Markdown summary to prepare for a doctor's visit |

* **Privacy:** the tools run on your computer and open the library so that it can't be
  changed. But an assistant sends what it reads to its AI provider, unless the model
  runs locally. That includes session names and notes.
* The assistant can misread numbers. They are personal self-tracking data, not a
  diagnosis.
* The posture comes from the paired position recording, with the shift and flip saved in
  the window.
* `--data-dir PATH` selects a folder with `library.db` and `positions`. Without it, the
  usual library is used.

### Query command

```
.venv/bin/python -m cms50mgr query --list                    all tools with their JSON Schemas
.venv/bin/python -m cms50mgr query list_sessions --from-date 2025-01-01
.venv/bin/python -m cms50mgr query get_desat_events --session-id 1 --min-drop 4 --posture BACK
.venv/bin/python -m cms50mgr query slice_waveform --session-id 1 --start-s 3600 --end-s 3900 --step-s 5
.venv/bin/python -m cms50mgr query compare_sessions --session-ids 1 2 3
.venv/bin/python -m cms50mgr query get_session_summary --args '{"session_id": 1}'
```

Errors go to stderr, with exit code 1 (2 for a malformed command line).

### MCP server

`python -m cms50mgr mcp` speaks MCP over stdin and stdout; the client starts it. In the
examples, replace `/path/to/cms50-manager` with the full path of this folder. On Windows
the command is `C:\\path\\to\\cms50-manager\\.venv\\Scripts\\python.exe`, with doubled
backslashes in JSON.

**Claude Desktop** (Settings > Developer > Edit Config, `claude_desktop_config.json`) and
**Cursor** (`~/.cursor/mcp.json`) use the same format. Restart the app afterwards.

```json
{
  "mcpServers": {
    "cms50": {
      "command": "/path/to/cms50-manager/.venv/bin/python",
      "args": ["-m", "cms50mgr", "mcp"],
      "env": { "PYTHONPATH": "/path/to/cms50-manager" }
    }
  }
}
```

For another library, use `"args": ["-m", "cms50mgr", "mcp", "--data-dir", "/path/to/folder"]`.

**mcporter** reads the same JSON from `~/.mcporter/mcporter.json`. To check it:

```bash
mcporter list cms50
mcporter call cms50.get_posture_correlation session_id=1
```

**OpenClaw** ignores `PYTHONPATH`, so set the working folder instead:

```bash
openclaw mcp set cms50 '{"command": "/path/to/cms50-manager/.venv/bin/python", "args": ["-m", "cms50mgr", "mcp"], "cwd": "/path/to/cms50-manager"}'
openclaw mcp probe cms50
```

## Notes

* **How the measures are defined** (all in `cms50mgr/analysis.py`). There is no
  standard algorithm for finding dips, so these are this app's own rules. They
  have not been validated against sleep studies. Compare numbers only between
  recordings analysed by the same version.
  * **Dip (desaturation):** a fall in SpO₂ to 3 or more points below the
    baseline, with at least 5 seconds in total that low. The baseline is the
    median of the previous 2 minutes of readings outside dips, leaving out the
    newest 10 seconds. A dip runs from where SpO₂ leaves the baseline until it
    is back within 1 point for 3 seconds. It also ends at a missing reading,
    after 3 minutes without recovery (then at the last reading that low), or when SpO₂ rises 3 points and falls 3
    again. That second fall is a new dip, measured from the same baseline. Low readings
    right after a gap aren't counted, because their fall wasn't recorded.
  * **ODI3** and **ODI4** are the dips at least 3 and at least 4 points deep, per hour
    of usable readings. Dips of 3-4 points also occur in ordinary fluctuation,
    so the depth and the lowest reading say more than the count.
  * **Pulse rise:** the pulse within 30 s after the dip's lowest reading is at
    least 6 bpm above its average in the 30 s before the dip. Movement and
    waking cause this too, so it doesn't confirm a dip.
  * **Time below 90%, at 88% or lower, and at 80% or lower** counts every second
    with a reading, including readings while the sensor settles after being put
    on. The **longest stretch** ends at a missing reading.
* **What this can't tell you:** the oximeter measures oxygen and pulse, not
  breathing or sleep. Dips are changes in SpO₂, not apneas or hypopneas, and
  ODI is not AHI. ODI uses recording time, not sleep time. A low ODI doesn't
  rule out sleep apnea. The oximeter's averaging time isn't known, so brief
  dips may look shallower or be missed.
* Some oximeters report no start date (year 0). Those sessions get the
  download time as their start, a note saying so, and are recognised again by
  their content instead of their start time.
* Start times come from the oximeter's clock, so use **Set oximeter clock**
  if they look wrong. The app remembers in `library.db` when it did that.
* The protocol notes are in `cms50mgr/protocol.py`. They were worked out from
  SleepyHead's CMS50F v3.7 loader, but this is an independent implementation.

## Tests

```
.venv\Scripts\python -m unittest discover -s tests
```

The tests run against a simulated oximeter, so no device is needed.
