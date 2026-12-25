"""Read-only tools that let an AI assistant query the library.

One registry (TOOLS) holds each tool's name, description, JSON Schema and
handler. The MCP server, the `query` command and any other front end use it
through `call_tool`, and describe the tools with `mcp_tool_specs` or
`openai_tool_specs`.

Every number comes from analysis.analyze and positions.posture_stats, so it
matches the window and the reports. The library is opened read-only for each
call, so a call sees the current data and can never change it.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from . import analysis, positions
from .analysis import Analysis, percent
from .report import brief_markdown
from .store import Library, Session, default_library_path

MAX_POINTS = 600             # most rows slice_waveform returns per call
POSTURE_CHANGE_S = 60        # report a change of posture this soon after a dip

NOTE = ("Personal self-tracking data, not a diagnosis. Dips are changes in SpO2, not apneas, and ODI "
        "is not AHI. Averages, percentages below 90% and rates count only seconds with a reading.")
POSTURE_NOTE = ("A dip counts toward the posture at the second it starts. Rates are per hour of usable "
                "readings in that posture, null below one hour. Posture null = no position reading.")


class ToolError(Exception):
    """A call that can't be answered; the message is for the caller."""


class UnknownTool(ToolError):
    pass


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict             # JSON Schema of the arguments
    handler: Callable[..., dict]


TOOLS: dict[str, Tool] = {}


def _tool(description: str, required: tuple[str, ...] = (), **properties: dict):
    """Register a function (library, **arguments) -> JSON-serialisable dict."""
    def register(fn: Callable[..., dict]) -> Callable[..., dict]:
        schema = {"type": "object", "properties": properties, "required": list(required),
                  "additionalProperties": False}
        TOOLS[fn.__name__] = Tool(fn.__name__, description, schema, fn)
        return fn
    return register


def _int(description: str, **rules) -> dict:
    return {"type": "integer", "description": description, **rules}


def _ids(minimum: int) -> dict:
    return {"type": "array", "items": {"type": "integer"}, "minItems": minimum, "maxItems": 30,
            "uniqueItems": True, "description": "Session ids from list_sessions"}


SESSION_ID = _int("Session id from list_sessions")


# ---------- calling ----------
def _check(name: str, value: Any, schema: dict) -> Any:
    """Check a value against the parts of JSON Schema used in this module."""
    kind = schema["type"]
    if kind == "integer":
        if isinstance(value, float) and value.is_integer():
            value = int(value)                      # JSON Schema counts 9.0 as an integer
        if not isinstance(value, int) or isinstance(value, bool):
            raise ToolError(f"{name} must be a whole number.")
        if value < schema.get("minimum", value):
            raise ToolError(f"{name} must be at least {schema['minimum']}.")
        if value > schema.get("maximum", value):
            raise ToolError(f"{name} must be at most {schema['maximum']}.")
    elif kind == "string":
        if not isinstance(value, str):
            raise ToolError(f"{name} must be a string.")
        if value not in schema.get("enum", [value]):
            raise ToolError(f"{name} must be one of {', '.join(schema['enum'])}.")
    elif kind == "array":
        if not isinstance(value, list):
            raise ToolError(f"{name} must be a list.")
        value = [_check(f"each of {name}", v, schema["items"]) for v in value]
        if not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise ToolError(f"{name} must have {schema['minItems']} to {schema['maxItems']} entries.")
        if len(set(value)) < len(value):
            raise ToolError(f"{name} must not repeat an entry.")
    return value


def _check_args(tool: Tool, args: Any) -> dict:
    if not isinstance(args, dict):
        raise ToolError("The arguments must be a JSON object.")
    known = tool.parameters["properties"]
    for name in args:
        if name not in known:
            raise ToolError(f"{tool.name} has no argument {name!r}. It takes: {', '.join(known)}.")
    out = {}
    for name, schema in known.items():
        if args.get(name) is not None:              # models often send null for "not given"
            out[name] = _check(name, args[name], schema)
        elif name in tool.parameters["required"]:
            raise ToolError(f"{tool.name} needs the argument {name}.")
    return out


def call_tool(name: str, args: Optional[dict] = None, library_path: Optional[Path] = None) -> dict:
    """Run a tool and return its JSON-serialisable result. Raises ToolError."""
    tool = TOOLS.get(name)
    if tool is None:
        raise UnknownTool(f"Unknown tool {name!r}. Available: {', '.join(TOOLS)}.")
    checked = _check_args(tool, {} if args is None else args)
    path = Path(library_path) if library_path else default_library_path()
    if not path.is_file():
        raise ToolError(f"There is no library at {path}.")
    try:
        with closing(Library(path, read_only=True)) as lib:
            return tool.handler(lib, **checked)
    except sqlite3.Error as e:
        raise ToolError(f"Can't read the library {path}: {e}") from e


def mcp_tool_specs() -> list[dict]:
    """The tools as the MCP method tools/list returns them."""
    return [{"name": t.name, "description": t.description, "inputSchema": t.parameters,
             "annotations": {"readOnlyHint": True, "openWorldHint": False}} for t in TOOLS.values()]


def openai_tool_specs() -> list[dict]:
    """The tools for the `tools` field of an OpenAI-compatible chat completion.
    Run each returned call with call_tool(name, json.loads(arguments))."""
    return [{"type": "function", "function": {
        "name": t.name, "description": t.description, "parameters": t.parameters}}
        for t in TOOLS.values()]


# ---------- shared pieces ----------
@dataclass
class _Night:
    """A session with everything the tools derive from it."""
    session: Session
    analysis: Analysis
    position: dict                          # how the position file was paired, or why not
    postures: list[Optional[str]]           # one per second; empty without positions

    def stats(self) -> list[positions.PostureStats]:
        if not self.postures:
            return []
        return positions.posture_stats(self.session, self.analysis.dips, self.postures)

    def posture_at(self, second: int) -> Optional[str]:
        return self.postures[second] if second < len(self.postures) else None


def _get(lib: Library, sid: int) -> Session:
    try:
        return lib.get(sid)
    except KeyError as e:
        raise ToolError(f"{e.args[0]}. Use list_sessions to see the ids.") from e


def _position_path(lib: Library, s: Session, spans: dict) -> Optional[Path]:
    """The file chosen by hand, which may be gone or not a regular file, or the match."""
    link = lib.position_link(s.id)
    return link.path or positions.find_match(s, positions.positions_dir(lib.path), link.offset_s, spans)


def _load(lib: Library, sid: int, spans: Optional[dict] = None) -> _Night:
    """`spans` is the cache of positions.find_match, to share between sessions."""
    s = _get(lib, sid)
    postures: list[Optional[str]] = []
    path = _position_path(lib, s, {} if spans is None else spans)
    if path is None:
        info = {"paired": False, "reason": "No position recording overlaps this session."}
    else:
        link = lib.position_link(sid)
        try:
            rec = positions.read_positions(path)
        except positions.PositionError as e:
            info = {"paired": False, "reason": str(e)}
        else:
            postures = positions.align(s, rec, link.offset_s, link.flip)
            info = {"paired": True, "file": path.name,
                    "matched_by": "hand" if link.path else "time",
                    "offset_s": link.offset_s, "screen_inward": link.flip,
                    "unusable_rows": rec.skipped}
            if not any(postures):
                postures = []
                info = {"paired": False, "reason": f"{path.name} has no positions during this session."}
    return _Night(s, analysis.analyze(s), info, postures)


def _local(s: Session, second: int) -> str:
    return (s.start + timedelta(seconds=second)).isoformat()


def _identity(s: Session) -> dict:
    return {"session_id": s.id, "start": s.start.isoformat(), "end": s.end.isoformat()}


def _oximetry(s: Session, a: Analysis) -> dict:
    st = a.stats
    return {
        "duration_s": st.duration_s, "usable_s": st.valid_s,
        "usable_pct": percent(st.valid_s, st.duration_s),
        "avg_spo2": st.spo2_mean, "min_spo2": st.spo2_min,
        "min_spo2_at": None if st.spo2_min_at is None else _local(s, st.spo2_min_at),
        "below_90_s": st.below_90_s, "below_90_pct": percent(st.below_90_s, st.valid_s),
        "longest_below_90_s": st.longest_below_90_s,
        "at_most_88_s": st.at_most_88_s, "at_most_80_s": st.at_most_80_s,
        "odi3_per_h": st.odi3, "dips3": st.dips3, "odi4_per_h": st.odi4, "dips4": st.dips4,
        "avg_pulse": st.pulse_mean, "min_pulse": st.pulse_min, "max_pulse": st.pulse_max}


def _posture(p: positions.PostureStats) -> dict:
    return {
        "posture": p.posture, "duration_s": p.duration_s,
        "duration_min": round(p.duration_s / 60, 1), "pct_of_session": p.percent,
        "usable_s": p.valid_s, "avg_spo2": p.spo2_mean, "min_spo2": p.spo2_min,
        "below_90_s": p.below_90_s, "below_90_pct": percent(p.below_90_s, p.valid_s),
        "odi3_per_h": p.odi3, "dips3": p.dips3, "odi4_per_h": p.odi4, "dips4": p.dips4,
        "avg_pulse": p.pulse_mean}


def _definitions(*notes: str) -> str:
    return " ".join((analysis.DIP_DEFINITION, *notes, NOTE))


# ---------- the tools ----------
def _date(name: str, text: Optional[str]) -> Optional[date]:
    try:
        return date.fromisoformat(text) if text is not None else None
    except ValueError:
        raise ToolError(f"{name} must be a date like 2025-01-31.") from None


@_tool("List recorded oximetry sessions, newest first, with their ids and headline figures. Start here "
       "to find session ids. Times are local, from the oximeter's clock.",
       limit=_int("Most sessions to return", minimum=1, maximum=100, default=20),
       from_date={"type": "string", "description": "Only sessions that started on or after this date, "
                  "YYYY-MM-DD. A recording started after midnight has the later date."},
       to_date={"type": "string", "description": "Only sessions that started on or before this date, "
                "YYYY-MM-DD"})
def list_sessions(lib: Library, limit: int = 20, from_date: Optional[str] = None,
                  to_date: Optional[str] = None) -> dict:
    first, last = _date("from_date", from_date), _date("to_date", to_date)
    ids = [i for i, start in lib.starts()
           if (first is None or start.date() >= first) and (last is None or start.date() <= last)]
    spans: dict = {}
    rows = []
    for sid in ids[:limit]:
        s = lib.get(sid)
        st = analysis.analyze(s).stats
        path = _position_path(lib, s, spans)
        rows.append({**_identity(s), "name": s.name, "duration_s": st.duration_s,
                     "usable_s": st.valid_s, "avg_spo2": st.spo2_mean, "min_spo2": st.spo2_min,
                     "odi3_per_h": st.odi3, "odi4_per_h": st.odi4,
                     "has_position_file": path is not None and os.path.isfile(path)})
    return {"matching": len(ids), "returned": len(rows), "sessions": rows}


@_tool("Summary of one session: metadata, oximetry statistics, and the main figures per sleep posture "
       "when a position recording is paired.", ("session_id",), session_id=SESSION_ID)
def get_session_summary(lib: Library, session_id: int) -> dict:
    n = _load(lib, session_id)
    s = n.session
    keep = ("posture", "duration_min", "pct_of_session", "avg_spo2", "min_spo2", "odi3_per_h", "dips3")
    return {**_identity(s), "name": s.name, "notes": s.notes, "model": s.model,
            "downloaded_at": s.downloaded_at.isoformat() if s.downloaded_at else None,
            "oximetry": _oximetry(s, n.analysis), "position": n.position,
            "postures": [{k: row[k] for k in keep} for row in map(_posture, n.stats())],
            "definitions": _definitions(POSTURE_NOTE)}


@_tool("Oximetry per sleep posture for one session: time in each posture, SpO2, time below 90%, dips and "
       "dips per hour (ODI3, ODI4), and pulse. Compare the dip counts as well as the rates: with few "
       "dips a difference can be chance.", ("session_id",), session_id=SESSION_ID)
def get_posture_correlation(lib: Library, session_id: int) -> dict:
    n = _load(lib, session_id)
    return {**_identity(n.session), "position": n.position,
            "postures": [_posture(p) for p in n.stats()],
            "definitions": _definitions(POSTURE_NOTE)}


@_tool("SpO2 dips of one session with time, depth, lowest reading, and posture. Listed in time order; if "
       "more match than `limit`, the deepest ones are kept. posture_at_recovery is the posture in the "
       "first second after the dip, null if SpO2 did not recover. next_posture_change is the first "
       f"different posture within {POSTURE_CHANGE_S} s after the dip.",
       ("session_id",), session_id=SESSION_ID,
       min_drop=_int(f"Least depth in SpO2 points below the baseline. Dips under {analysis.DIP_DROP} "
                     "points are not detected.", minimum=analysis.DIP_DROP, maximum=100,
                     default=analysis.DIP_DROP),
       posture={"type": "string", "enum": list(positions.POSTURES),
                "description": "Only dips that start in this posture"},
       limit=_int("Most dips to return", minimum=1, maximum=200, default=50))
def get_desat_events(lib: Library, session_id: int, min_drop: int = analysis.DIP_DROP,
                     posture: Optional[str] = None, limit: int = 50) -> dict:
    n = _load(lib, session_id)
    s = n.session
    if posture and not n.postures:
        raise ToolError(f"Can't filter by posture: {n.position['reason']}")
    dips = [d for d in n.analysis.dips
            if d.depth >= min_drop and (posture is None or n.posture_at(d.start) == posture)]
    kept = sorted(sorted(dips, key=lambda d: -d.depth)[:limit], key=lambda d: d.start)

    def next_change(end: int) -> Optional[dict]:
        before = n.posture_at(end - 1)
        for i, p in enumerate(n.postures[end:end + POSTURE_CHANGE_S + 1]):
            if p and before and p != before:
                return {"to": p, "seconds_after_end": i}
        return None

    return {**_identity(s), "position": n.position, "matching": len(dips), "returned": len(kept),
            "events": [{
                "start": _local(s, d.start), "end": _local(s, d.end), "offset_s": d.start,
                "duration_s": d.length_s, "drop_points": d.depth, "baseline_spo2": d.baseline,
                "nadir_spo2": d.nadir, "nadir_at": _local(s, d.nadir_at), "recovered": d.recovered,
                "posture_at_start": n.posture_at(d.start),
                "posture_at_recovery": n.posture_at(d.end) if d.recovered else None,
                "next_posture_change": next_change(d.end)} for d in kept],
            "definitions": _definitions()}


@_tool("Raw readings of part of a session, one row per step_s seconds. Seconds count from the start of "
       f"the session; end_s is exclusive. At most {MAX_POINTS} rows per call: if truncated, continue "
       "from next_start_s. With step_s above 1 the seconds in between are skipped, not averaged; "
       "min_spo2_in_range covers all of them. null = no reading.",
       ("session_id", "start_s", "end_s"), session_id=SESSION_ID,
       start_s=_int("First second", minimum=0), end_s=_int("End second, exclusive", minimum=1),
       step_s=_int("Seconds between rows", minimum=1, maximum=3600, default=1))
def slice_waveform(lib: Library, session_id: int, start_s: int, end_s: int, step_s: int = 1) -> dict:
    n = _load(lib, session_id)
    s = n.session
    if end_s <= start_s:
        raise ToolError("end_s must be greater than start_s.")
    if start_s >= len(s.samples):
        raise ToolError(f"start_s is past the end: the session has {len(s.samples)} seconds.")
    wanted = min(end_s, len(s.samples))
    end = min(wanted, start_s + MAX_POINTS * step_s)
    o2, pulse = analysis.valid_series(s)
    return {**_identity(s), "start_s": start_s, "end_s": end, "step_s": step_s,
            "truncated": end < wanted, "next_start_s": end if end < wanted else None,
            "min_spo2_in_range": min((v for v in o2[start_s:end] if v), default=None),
            "position": n.position,
            "columns": ["offset_s", "local_time", "spo2", "pulse", "posture"],
            "rows": [[i, _local(s, i), o2[i] or None, pulse[i] or None, n.posture_at(i)]
                     for i in range(start_s, end, step_s)]}


@_tool("Compare several sessions side by side, oldest first: oximetry statistics of each, then the same "
       "sessions grouped by sleep posture.", ("session_ids",), session_ids=_ids(2))
def compare_sessions(lib: Library, session_ids: list[int]) -> dict:
    spans: dict = {}
    nights = sorted((_load(lib, i, spans) for i in session_ids), key=lambda n: n.session.start)
    by_posture: dict[Optional[str], list[dict]] = {p: [] for p in (*positions.POSTURES, None)}
    for n in nights:
        for row in map(_posture, n.stats()):
            by_posture[row.pop("posture")].append({"session_id": n.session.id, **row})
    return {"sessions": [{**_identity(n.session), "name": n.session.name,
                          **_oximetry(n.session, n.analysis), "position": n.position} for n in nights],
            "by_posture": [{"posture": p, "sessions": rows} for p, rows in by_posture.items() if rows],
            "definitions": _definitions(POSTURE_NOTE)}


@_tool("Markdown summary of one or more sessions to prepare for a doctor's visit. It is personal "
       "self-tracking data, not a diagnosis; pass it on without adding one. Session names and notes "
       "are left out.", ("session_ids",), session_ids=_ids(1))
def generate_doctor_brief(lib: Library, session_ids: list[int]) -> dict:
    spans: dict = {}
    nights = [_load(lib, i, spans) for i in session_ids]
    return {"session_ids": session_ids, "format": "markdown",
            "markdown": brief_markdown([(n.session, n.analysis, n.stats()) for n in nights])}
