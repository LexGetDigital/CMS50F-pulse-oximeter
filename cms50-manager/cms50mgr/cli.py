"""Command-line interface:  python -m cms50mgr <command>  (no command = GUI)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import analysis, service
from .protocol import OximeterError, find_ports
from .report import report_text
from .store import Library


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
    args = ap.parse_args(argv)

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
            print(f"Sent {service.sync_clock(args.port):%Y-%m-%d %H:%M:%S}. Check the oximeter's clock.")
    except (OximeterError, KeyError) as e:   # KeyError: no session with that id
        print(f"error: {e.args[0]}", file=sys.stderr)
        return 1
    finally:
        lib.close()
    return 0
