# CLAUDE.md

Guidance for maintaining this workspace. The active project is
**`cms50-manager/`**, a Python app that downloads overnight SpO₂/pulse
recordings from a Contec CMS50F oximeter and produces a summary for a
sleep doctor. Everything else is reference material.

## Context that shapes decisions

* **This is medical data that may inform a clinical evaluation.** A typical
  use is screening overnight recordings for dips into the low 80s or lower,
  which can indicate pauses in breathing. Accuracy and honesty beat polish:
  * Never interpolate, smooth, or invent samples. A second with no reading is
    stored as `(0, 0)` and exported as blank or `null`. It must never be shown
    as a value.
  * When a statistic depends on a definition, say which one. Examples: ODI
    drop size and minimum length, whether "time below 90%" counts only valid
    seconds, how stretches separated by gaps are handled.
  * Don't present the numbers as a diagnosis. The report is for the clinician.
* **Real data lives outside the repo** at `Documents\CMS50 Manager\library.db`
  (the real Documents folder, which may be OneDrive-redirected; `store.documents_dir()` resolves it). Tests and
  experiments must use `--library PATH`, the `CMS50_LIBRARY` environment
  variable, or a temp file, and never the real library. Don't alter or delete
  sessions in it unless the user asks.
* **Never send a write command to the oximeter** without the user's explicit
  go-ahead. Write commands are erase (`0xAE`), set clock (`0xB1`/`0xB2`), and
  set device ID. Reading (`0xA2`–`0xAB`, `0xB0`) is safe.

## Privacy: zero personal health data in the repo

The repo is public. The standard is **zero personal data**: the only data in
it is synthetic, plus anything derived from synthetic data.

* Never commit recordings, libraries, exports, or anything derived from them:
  no numbers, statistics, dates or times of recorded sessions, screenshots
  or graphs made from them, and no anecdotes about the user's nights. This applies
  to code comments, docs, tests, commit messages and PR text alike.
* Explain design decisions in general terms ("ordinary jitter makes the max
  baseline overcount"), not with results from recorded sessions. Recordings can
  inform a decision locally; only the reasoning goes in the repo.
* Tests and examples use generated data (`make_session`, `FakeOximeter`,
  `random.Random(seed)`) with neutral dates. Screenshots or charts for docs must
  be rendered from a synthetic library (`--library` pointing at a generated
  file), never the real one.
* Keep the user's medical context out of the repo entirely; the README
  describes the use case generically.
* `tools/privacy_check.py` runs as a pre-commit and commit-msg hook. It blocks
  data files and phrases that point at recorded sessions, and also reads
  personal terms from the untracked `.git/info/privacy-patterns`. It's a safety
  net, not a substitute for checking: read the staged diff before committing.

## Layout

```
cms50-manager/
  CMS50 Manager.cmd     launcher: creates .venv on first run, starts the GUI (pythonw)
  requirements.txt      pyserial only. Keep dependencies minimal (tkinter is stdlib).
  cms50mgr/
    protocol.py         serial protocol: packet framing, commands, download
    store.py            SQLite library (Session, Library), sample packing
    analysis.py         dips and stats (analyze -> Analysis), CSV/JSON/summary export
    report.py           plain-text summary for a clinician
    positions.py        sleep-position CSVs: pairing, stats per posture, SomnoPose export
    service.py          device+library operations shared by CLI and GUI
    agent_tools.py      read-only tools for AI assistants: one registry with JSON Schemas,
                        used by the MCP server, `query` and any other front end
    mcp_server.py       MCP over stdio (newline-delimited JSON-RPC, stdlib only)
    copilot.py          Copilot without the window: settings, HTTP client (stdlib), tool-calling
                        loop, prompts of the quick actions, clock times in answers
    copilot_panel.py    Copilot side panel and settings dialog (tkinter)
    cli.py              argparse CLI; no subcommand = GUI
    gui.py              tkinter app; Chart is a hand-drawn Canvas (no matplotlib):
                        min/max binning, shaded dips and gaps, drag to zoom
  tests/fakes.py             FakeOximeter (simulated CMS50F) and make_session
  tests/test_device.py       protocol, library, CLI against the simulated oximeter
  tests/test_analysis.py     statistics on synthetic traces
  tests/test_positions.py    position files, pairing, stats per posture, SomnoPose export
  tests/test_clock_scripts.py  sync_clock.sh and pull_sessions.sh against a fake adb
  tests/test_report.py       the clinician report, word for word
  tests/test_agent_tools.py  agent tools, MCP server and `query` on a synthetic library
  tests/test_copilot.py      Copilot client against a scripted server on this computer
  tests/test_gui.py          the window and the Copilot panel on a synthetic library, off screen
position-logger-android/    Android app: logs chest position at 1 Hz (no Gradle; see its README)
tools/privacy_check.py      commit hook: blocks data files and real-data references
docs/                       design notes (google-health-sleep.md: planned Fitbit sleep import)
```

Some working copies also have untracked, git-ignored reference folders:
`sleepyhead/` (GPLv3 source), its build outputs, and `exports/`. Leave them.

## Commands

After cloning, install the privacy hooks once, from the repo root:
`python tools/privacy_check.py --install`.

Run from `cms50-manager/`, in PowerShell:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests   # tests (no device needed)
.\.venv\Scripts\python.exe -m cms50mgr -v device           # talk to the real oximeter; -v dumps TX/RX
.\.venv\Scripts\python.exe -m cms50mgr list                # sessions in the real library (read-only)
.\.venv\Scripts\python.exe -m cms50mgr --library $env:TEMP\t.db gui   # GUI on a scratch library
```

* The venv's `python.exe` is a launcher that spawns a child process. To find
  the GUI window, look it up by its title "CMS50 Manager", not by the
  Start-Process PID.
* A window screenshot needs `PrintWindow` through ctypes. PowerShell's
  `System.Drawing` route failed here.

## Protocol facts (verified on real hardware unless noted)

* CP210x USB-UART, VID `10C4` / PID `EA60`, usually **COM3**, 115200 8N1, no
  DTR/RTS dependence.
* The **COM port exists whenever the cable is plugged in.** The oximeter
  answers only while it's switched on. Total silence (no bytes at all) means
  it's off or asleep, not a protocol bug. Check device state before debugging
  code.
* Commands are 9 bytes: `7D 81 <cmd> <a1> <a2> 80 80 80 80`, with args in the
  low 7 bits. Replies are a type byte (< 0x20) plus a fixed-length payload,
  with every payload byte ≥ 0x80. Payload byte 1 holds the stripped high bits
  of the bytes after it. `PacketReader` resyncs on garbage.
* The device reports `model "CMS50F"`, `vendor "Contec"`, `device_id "CMS50F"`,
  and `user "user"`. The library de-duplicates on `(device_id, start)`.
* **No known command reads the oximeter's current time**, only the start and length of stored
  sessions. So clock drift can't be measured. `service.clock_status` reports what the sessions
  prove (a minimum) and when this app last set the clock. Never present that as the exact drift.
* Session duration: the raw value ÷ 2 equals the sample count (1 Hz). Session
  data arrives as `0x0F` packets with 3 (SpO₂, pulse) pairs each, and the last
  packet is padded. `pulse == 0xFF` or SpO₂ outside 1–100 means no reading.
* There's no end-of-data marker, so the download ends after `SILENCE_S` of
  silence. The received sample count must equal the reported length (after
  trimming the padding); otherwise nothing is saved, because a lost packet
  would shift every later reading in time.
* A listing goes stale when a new recording replaces the old one, so
  `service.download` re-reads the session list and refuses if it changed.
* Sessions **survive power-off and repeated downloads**, and read back
  byte-identical. A new recording seems to replace the old one (the device held
  one session in testing; overwrite behaviour not confirmed directly).
* **A recording that stops early isn't finalized** (observed after an
  unexplained stop, probably power loss). The session had the new start time but
  reported the *previous* session's length, and after the first few seconds
  every sample read back as raw `FF FF` (blank memory), which decodes as
  "no reading". So the device clears the data area when a recording starts and
  updates the length only when it stops cleanly. Don't trust the reported
  length on its own. `service.download` rejects sessions with fewer than
  `MIN_VALID_S` valid seconds and remembers them in `failed_downloads`.
* Not yet exercised on hardware: erase, set clock (whether it's acknowledged
  is unknown), and multiple stored sessions.
* CMS50H/I models send samples as `0x09` packets and report the length in
  quarter seconds, per other loaders. Not implemented: we can't verify it.
* A session date with year 0 means the model has no clock (per OSCAR's
  loader; not seen on our device). `session_start` returns `None`, and
  `service.download` dedupes such sessions on sample content.
* OSCAR's loader also reads a user count with command `0xAD` (multi-user
  devices). Its reply packet isn't known; probe with `-v` on hardware before
  relying on it.

### Bugs already hit (don't reintroduce)

* `PacketReader.feed` must **return a list** and leftover packets must go into
  `CMS50F.pending`. A lazy generator that's abandoned mid-iteration never trims
  its buffer, so the next query receives the previous reply.
* An incomplete packet at the end of the buffer must still be checked for
  embedded type bytes. Otherwise a stray byte stalls the parser.
* **Dip baseline: the lagged median of recent non-dip seconds.** Not the
  maximum or a high percentile: at 1% resolution ordinary jitter makes them sit
  above the typical level, so normal readings count as dips. Not the mean: the
  start of a gradual fall pulls it down, so an exact 3-point dip measures less
  than 3. The median can still flip by one point, which moves borderline
  3-point dips in or out, so small differences in ODI3 mean nothing.
* **Don't require 10 consecutive seconds at 3 points down.** That rule belongs
  to airflow, not SpO₂, and it drops short, deep V-shaped dips while keeping
  shallower long ones. `DIP_LOW_S` is a total, and a dip runs from leaving the
  baseline to recovery.
* **Count a dip only if its fall was recorded.** Low readings straight after a
  gap are often the sensor settling. The raw readings, the lowest value and the
  times below a threshold still include them.
* **Count a dip's low seconds between its final start and end.** A new fall moves the
  end back to the peak, so a counter kept while scanning includes seconds of the next
  dip and counts one event twice.
* **One detector pass feeds everything** (`analysis.analyze`). ODI4 is the
  number of listed dips at least 4 points deep, so every count can be traced to
  a dip on the chart. A second pass with another threshold has its own baseline
  and contradicts the displayed depths.
* **Don't use a fixed whole-night baseline for dips** (OSCAR's default: 90th
  percentile of the first hour). SpO₂ drifts 1-3 points with sleep stage and
  position, so a fixed threshold lands inside the normal range and counts drift.
* **Don't count raw pulse swings** (e.g. >=5 bpm within 8 s). Normal
  heart-rate variability produces many per hour. Pulse only matters as a
  response to a dip; see `attach_pulse`. The 6 bpm threshold was chosen so
  that random moments without a dip rarely meet the same test.

## Device support policy

The project will be published, and "CMS50" covers many incompatible devices.
Be explicit:

* `protocol.TESTED_MODELS` lists models verified end-to-end **on real
  hardware**. Add a model only after a real download has been checked. A
  successful handshake isn't enough. Any other model gets a warning in the CLI
  and the GUI.
* The support table in `cms50-manager/README.md` is the public statement.
  Update it with every support change, and keep three buckets: verified,
  untested (same protocol), not supported.
* Never claim support from SleepyHead's lists alone. They show which protocol
  family a device belongs to, not that it works with our code.
* When generalizing (for example, adding the 19200-baud streaming protocol for
  CMS50D+/E), keep each protocol in its own module behind a common interface,
  and give `FakeOximeter`-style tests to each.

## Licensing

SleepyHead is GPLv3. `cms50mgr` is an **independent reimplementation** from
protocol knowledge. Don't copy code from `sleepyhead/` into `cms50mgr`. Read
it for facts, then write our own.

## Agent tools (`cms50mgr/agent_tools.py`)

* Add or change a tool only in `TOOLS`. Front ends call `call_tool` and take their
  descriptions from `mcp_tool_specs` or `openai_tool_specs`.
* Tools never write: `call_tool` opens the library with `read_only=True`.
* Numbers come from `analysis.analyze` and `positions.posture_stats`, never from a
  calculation of their own. Results state the definitions they depend on.
* Keep results small enough for a model to read. Limits and skipped data are stated in
  the result, never silent.
* In `mcp_server.py`, stdout carries protocol messages only.

## Copilot (`cms50mgr/copilot.py`, `copilot_panel.py`)

* It reaches the library only through `agent_tools.call_tool`. Don't put figures of your own
  in a prompt; the app may point at a dip or a window, and the model looks up the numbers.
* The system prompt's limits (no diagnosis, no treatment, no CPAP pressures, no invented
  numbers) and the disclaimer in the panel stay.
* `copilot.json` holds an API key: owner-only file, never logged, never in an error message.
  Redirects are refused, because they would carry the key and the readings elsewhere.
* Credentials belong to one origin. `Settings` drops them when its address moves to another, and
  the settings dialog clears its fields. A key from the environment needs the user's opt-in for
  that server. A new base URL also cancels the running question and empties the history.
* Plain `http://` is refused outside this computer and the local network, by the address as written
  (`_check_transport`) and again by the resolved IP when connecting (`_connect_locally`). A name
  without a dot can lead to a public address. Connect to the IP that was checked; never resolve twice.
* The user must see where the data goes and whether an answer used any lookup.
* Tests use the scripted `FakeServer`, never a real model or address.

## Conventions

* Python 3.10, type hints, standard library first. Ask before adding a
  dependency (pyserial is the only one).
* Times are naive local datetimes from the oximeter clock, stored as ISO
  strings.
* Samples: `list[tuple[int, int]]` of (spo2, pulse) at 1 Hz, packed 2
  bytes/sample in SQLite. Schema changes need a migration for the existing
  `library.db`. Don't just change `SCHEMA`.
* The chart draws exactly the dips from `analysis.analyze`. Fix a wrong
  annotation in the detector, never in the drawing code.
* GUI work runs device I/O in a worker thread (`App._run`) and returns results
  through the `events` queue. Never touch Tk from the worker.
* Every behaviour change needs a test: `tests/test_device.py` (and
  `FakeOximeter`) for protocol or library changes, `tests/test_analysis.py` for
  statistics, `tests/test_gui.py` for the window. Real-device checks are manual (`-v device`), and the user
  has to switch the oximeter on first.

## Doctor report (`cms50mgr/report.py`)

A **plain-text block** to paste into a message to a clinician, such as a
patient-portal message. Rules:

* Short labelled lines, ASCII only, no tables: it must stay readable in a
  proportional font.
* No session names or notes, no diagnosis, no severity labels, no AHI and no
  apnea wording. Percentages and rates are of usable recording time.
* Totals are pooled over all seconds, never averages of nightly averages.
* The pulse response to dips is left out: it isn't specific to breathing.
* Say "recordings", identified by start time, not "nights": a recording that
  starts after midnight belongs to the evening before.

Deliberately not done, so don't add without a new reason: interpolating gaps,
artifact masks (a flatline rule flags ordinary data), configurable thresholds,
confidence scores, and an oxygen "area" metric that could be mistaken for
hypoxic burden.

Ideas: erase after download with confirmation; packaging as a single .exe.
