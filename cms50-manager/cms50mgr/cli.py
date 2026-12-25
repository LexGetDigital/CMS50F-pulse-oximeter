"""Command-line interface:  python -m cms50mgr <command>  (no command = GUI)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import agent_tools, analysis, service
from .protocol import OximeterError, find_ports
from .report import report_text
from .store import Library, default_library_path


def _print_device(info: service.DeviceInfo, lib: Library) -> None:
    print(f"{info.vendor} {info.model}  id={info.device_id!r}  user={info.user!r}  on {info.port}")
    if not info.tested:
        print(f"  WARNING: {info.untested_warning}")
    if not info.sessions:
        print("  (no sessions stored on the device)")
    for s in info.sessions:
        st = service.status(info, s, lib)
        start = s.start.strftime("%Y-%m-%d %H:%M:%S") if s.start else "unknown time"
        print(f"  #{s.index + 1}  {start}  {analysis.fmt_duration(s.duration_s)}"
              f"{'' if st == 'new' else f'  [{st}]'}")
    _print_clock_alert(info, lib)


def _print_clock_alert(info: service.DeviceInfo, lib: Library) -> None:
    alert = service.clock_status(info, lib).alert
    if alert:
        print(f"WARNING: {alert} 'sync-clock' sets it.", file=sys.stderr)


def _add_query_parser(sub) -> None:
    """`query`: one subcommand per agent tool, with flags made from its schema."""
    q = sub.add_parser("query", help="read-only queries on the library, as JSON")
    q.add_argument("--list", action="store_true", dest="list_tools",
                   help="print every tool with its JSON Schema")
    q.add_argument("--data-dir", type=Path, help="folder with library.db and positions/")
    tools = q.add_subparsers(dest="tool", metavar="tool")
    for tool in agent_tools.TOOLS.values():
        text = tool.description.replace("%", "%%")      # argparse formats help texts
        p = tools.add_parser(tool.name, help=text.split(". ")[0], description=text)
        p.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS,
                       help="folder with library.db and positions/")
        p.add_argument("--args", dest="json_args", metavar="JSON",
                       help="all arguments as one JSON object, instead of flags")
        for name, schema in tool.parameters["properties"].items():
            is_list = schema["type"] == "array"
            kind = schema["items"]["type"] if is_list else schema["type"]
            p.add_argument("--" + name.replace("_", "-"), dest="arg_" + name,
                           type=int if kind == "integer" else str, nargs="+" if is_list else None,
                           metavar=name.upper(), help=schema["description"].replace("%", "%%"))


def _query(args: argparse.Namespace, library: Path) -> int:
    if args.list_tools:
        print(json.dumps({"tools": agent_tools.mcp_tool_specs()}, indent=2))
        return 0
    flags = {k[4:]: v for k, v in vars(args).items() if k.startswith("arg_") and v is not None}
    try:
        if not args.tool:
            raise agent_tools.ToolError("Name a tool, or use --list to see them.")
        if args.json_args is not None:
            if flags:
                raise agent_tools.ToolError("Use either --args or flags, not both.")
            try:
                flags = json.loads(args.json_args)
            except ValueError as e:
                raise agent_tools.ToolError(f"--args is not valid JSON: {e}") from e
        result = agent_tools.call_tool(args.tool, flags, library)
    except agent_tools.ToolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cms50mgr", description="CMS50F oximeter downloader")
    ap.add_argument("--port", help="serial port (default: auto-detect CP210x)")
    ap.add_argument("--library", type=Path, help="library database path")
    ap.add_argument("-v", "--debug", action="store_true", help="print serial traffic")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("gui", help="open the window (default)")
    sub.add_parser("ports", help="list serial ports")
    sub.add_parser("device", help="show device info and stored sessions")
    dl = sub.add_parser("download", help="download sessions from the device")
    dl.add_argument("sessions", nargs="*", type=int,
                    help="session numbers as shown by 'device' (default: all new)")
    sub.add_parser("list", help="list sessions in the library")
    ex = sub.add_parser("export", help="export library sessions")
    ex.add_argument("ids", nargs="*", type=int, help="library ids (default: all)")
    ex.add_argument("-o", "--out", type=Path, default=Path("."), help="output folder")
    ex.add_argument("--format", choices=["csv", "json"], default="csv")
    ex.add_argument("--summary", action="store_true", help="also write sessions_summary.csv")
    rp = sub.add_parser("report", help="print a plain-text summary for a clinician")
    rp.add_argument("ids", nargs="*", type=int, help="library ids (default: all)")
    rm = sub.add_parser("delete", help="delete sessions from the library")
    rm.add_argument("ids", nargs="+", type=int)
    sub.add_parser("sync-clock", help="set the oximeter clock to this PC's time")
    mcp = sub.add_parser("mcp", help="serve the library to an MCP client over stdio (read-only)")
    mcp.add_argument("--data-dir", type=Path, help="folder with library.db and positions/")
    _add_query_parser(sub)
    args = ap.parse_args(argv)

    if args.cmd in ("mcp", "query"):     # these never open the library for writing
        if args.data_dir and args.library:
            ap.error("use either --library or --data-dir, not both")
        library = args.data_dir / "library.db" if args.data_dir else args.library or default_library_path()
        if args.cmd == "query":
            return _query(args, library)
        from .mcp_server import run as run_mcp
        return run_mcp(library)

    if args.cmd in (None, "gui"):
        from .gui import run
        return run(args.library)

    lib = Library(args.library)
    try:
        if args.cmd == "ports":
            for dev, desc, match in find_ports():
                print(f"{dev:8} {desc}{'   <- CMS50F' if match else ''}")
        elif args.cmd == "device":
            _print_device(service.read_device(args.port, args.debug), lib)
        elif args.cmd == "download":
            info = service.read_device(args.port, args.debug)
            if not info.tested:
                print(f"WARNING: {info.untested_warning}", file=sys.stderr)
            _print_clock_alert(info, lib)
            if args.sessions:
                idx = [n - 1 for n in args.sessions]
            else:
                idx = [s.index for s in info.sessions if service.status(info, s, lib) == "new"]
            if not idx:
                print("Nothing new to download.")
                return 0

            def prog(i, n, tot):
                print(f"\r  session #{i + 1}: {n}/{tot or '?'} s", end="", flush=True)

            for r in service.download(info, idx, lib, prog, args.debug):
                if r.failed:
                    print(f"\r  session #{r.index + 1}: {r.message}")
                    continue
                print(f"\r  session #{r.index + 1}: {r.samples} samples -> library id {r.library_id}"
                      f"{'' if r.created else ' (already had it)'}")
        elif args.cmd == "list":
            print(f"Library: {lib.path}")
            for s in lib.list():
                st = analysis.analyze(s).stats
                print(f"  {s.id:4}  {s.start:%Y-%m-%d %H:%M}  {analysis.fmt_duration(st.duration_s)}"
                      f"  SpO2 avg {st.spo2_mean} min {st.spo2_min}"
                      f"  pulse avg {st.pulse_mean}  {s.name}")
        elif args.cmd == "export":
            args.out.mkdir(parents=True, exist_ok=True)
            sessions = [lib.get(i) for i in args.ids] if args.ids else lib.list()
            fn = analysis.export_csv if args.format == "csv" else analysis.export_json
            for s in sessions:
                print(fn(s, args.out / analysis.default_filename(s, args.format)))
            if args.summary:
                print(analysis.export_summary_csv(sessions, args.out / "sessions_summary.csv"))
        elif args.cmd == "report":
            sessions = [lib.get(i) for i in args.ids] if args.ids else lib.list()
            print(report_text([(s, analysis.analyze(s)) for s in sessions]), end="")
        elif args.cmd == "delete":
            for i in args.ids:
                lib.get(i)   # raises if there's no such session
                lib.delete(i)
                print(f"deleted {i}")
        elif args.cmd == "sync-clock":
            print(f"Sent {service.sync_clock(args.port, lib):%Y-%m-%d %H:%M:%S}. Check the oximeter's clock.")
    except (OximeterError, KeyError) as e:   # KeyError: no session with that id
        print(f"error: {e.args[0]}", file=sys.stderr)
        return 1
    finally:
        lib.close()
    return 0
