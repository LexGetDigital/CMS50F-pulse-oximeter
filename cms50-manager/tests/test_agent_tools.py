"""The agent tools, the MCP server and the query command, on synthetic data."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from cms50mgr import agent_tools, analysis, cli, mcp_server, positions
from cms50mgr.agent_tools import TOOLS, ToolError, call_tool
from cms50mgr.store import Library, PositionLink
from test_positions import DIP, START, START_MS, write

NAMES = ["list_sessions", "get_session_summary", "get_posture_correlation", "get_desat_events",
         "slice_waveform", "compare_sessions", "generate_doctor_brief"]
SHALLOW = [94, 93] + [92] * 20 + [94, 95]                        # 4 points below 96
BLOCK = [96] * 1200
# Session 1: a deep and a shallow dip on the back, one deep dip on the right side,
# and a minute without readings.
O2 = BLOCK + DIP + BLOCK * 2 + SHALLOW + BLOCK + [96] * 3600 + DIP + BLOCK + [0] * 60 + BLOCK
TURN = 1200 + len(DIP) + 2400 + len(SHALLOW) + 5                 # shortly after the second dip
POSTURES = ["BACK"] * TURN + ["RIGHT"] * (len(O2) - TURN - 30)   # none for the last 30 s
PLAIN = [97] * 4000                                              # session 2, without positions


class Data(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "library.db"
        self.edit(lambda lib: (
            lib.add("d", "CMS50F", START, [(o, 60 if o else 0) for o in O2]),
            lib.add("d", "CMS50F", START + timedelta(days=2), [(o, 55) for o in PLAIN]),
            lib.update(1, name="private name", notes="private note")))
        (self.dir / "positions").mkdir()
        self.csv = write(self.dir / "positions" / "p.csv", POSTURES)

    def edit(self, change):
        lib = Library(self.path)
        change(lib)
        lib.close()

    def link(self, **kw):
        self.edit(lambda lib: lib.set_position_link(1, PositionLink(**kw)))

    def call(self, tool, **args):
        out = call_tool(tool, args, self.path)
        json.dumps(out, allow_nan=False)
        return out

    def fails(self, words, tool, **args):
        with self.assertRaisesRegex(ToolError, words):
            call_tool(tool, args, self.path)


class Tools(Data):
    def test_list_sessions(self):
        out = self.call("list_sessions")
        self.assertEqual([s["session_id"] for s in out["sessions"]], [2, 1])
        self.assertEqual([s["has_position_file"] for s in out["sessions"]], [False, True])
        self.assertEqual(out["sessions"][1]["min_spo2"], 86)
        limited = self.call("list_sessions", limit=1)
        self.assertEqual((limited["matching"], limited["returned"]), (2, 1))

    def test_list_sessions_by_date_includes_both_ends(self):
        def ids(**kw):
            return [s["session_id"] for s in self.call("list_sessions", **kw)["sessions"]]
        self.assertEqual(ids(from_date="2025-01-01", to_date="2025-01-01"), [1])
        self.assertEqual(ids(from_date="2025-01-02"), [2])
        self.assertEqual(ids(from_date="2025-01-04"), [])
        self.fails("to_date must be a date", "list_sessions", to_date="yesterday")

    def test_summary_matches_the_analysis(self):
        out = self.call("get_session_summary", session_id=1)
        lib = Library(self.path)
        self.addCleanup(lib.close)
        st = analysis.analyze(lib.get(1)).stats
        ox = out["oximetry"]
        self.assertEqual((ox["dips3"], ox["dips4"], ox["odi3_per_h"], ox["avg_spo2"], ox["below_90_s"]),
                         (st.dips3, st.dips4, st.odi3, st.spo2_mean, st.below_90_s))
        self.assertEqual((ox["duration_s"], ox["usable_s"]), (len(O2), len(O2) - 60))
        self.assertEqual((out["name"], out["notes"], out["model"]),
                         ("private name", "private note", "CMS50F"))
        self.assertEqual([p["posture"] for p in out["postures"]], ["BACK", "RIGHT", None])
        self.assertIn(analysis.DIP_DEFINITION, out["definitions"])

    def test_posture_correlation(self):
        out = self.call("get_posture_correlation", session_id=1)
        self.assertEqual((out["position"]["file"], out["position"]["matched_by"]), ("p.csv", "time"))
        back, right, none = out["postures"]
        self.assertEqual((back["duration_s"], back["dips3"], right["dips3"], none["dips3"]),
                         (TURN, 2, 1, 0))
        self.assertEqual(back["odi3_per_h"], round(2 * 3600 / TURN, 1))
        self.assertEqual(right["usable_s"], right["duration_s"] - 60)
        self.assertEqual((back["min_spo2"], back["below_90_s"], back["avg_pulse"]), (86, 23, 60))
        self.assertIsNone(none["odi3_per_h"])

    def test_saved_flip_offset_and_file_are_respected(self):
        def first(**kw):
            self.link(**kw)
            out = self.call("get_posture_correlation", session_id=1)
            return {p["posture"]: p["duration_s"] for p in out["postures"]}, out["position"]
        times, info = first(flip=True, offset_s=-100)
        self.assertEqual((times["STOMACH"], "RIGHT" in times, "LEFT" in times), (TURN - 100, False, True))
        self.assertEqual((info["offset_s"], info["screen_inward"]), (-100, True))
        other = write(self.dir / "other.csv", ["STOMACH"] * len(O2))
        times, info = first(path=other)
        self.assertEqual((times, info["matched_by"]), ({"STOMACH": len(O2)}, "hand"))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_position_files_that_are_not_regular_files_are_not_opened(self):
        fifo, link = self.dir / "fifo.csv", self.dir / "link.csv"
        os.mkfifo(fifo)
        link.symlink_to(fifo)
        # Opening a FIFO for reading blocks until something writes to it.
        with mock.patch.object(positions.os, "open", side_effect=AssertionError("opened")):
            for path in (fifo, link, Path(os.devnull), self.dir):
                with self.subTest(path):
                    self.link(path=path)
                    out = self.call("get_session_summary", session_id=1)
                    self.assertFalse(out["position"]["paired"])
                    self.assertIn("not a regular file", out["position"]["reason"])
                    self.assertEqual(out["postures"], [])
        self.assertEqual([s["has_position_file"] for s in self.call("list_sessions")["sessions"]],
                         [False, False])
        self.link()
        os.mkfifo(self.dir / "positions" / "a.csv")               # passed over when matching by time
        self.assertEqual(self.call("get_session_summary", session_id=1)["position"]["file"], "p.csv")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_file_replaced_by_a_fifo_while_opening_is_refused(self):
        regular = self.csv.stat()
        fifo = self.dir / "fifo.csv"
        os.mkfifo(fifo)
        with mock.patch.object(Path, "stat", return_value=regular):
            with self.assertRaisesRegex(positions.PositionError, "not a regular file"):
                positions.read_positions(fifo)

    def test_desat_events(self):
        out = self.call("get_desat_events", session_id=1)
        self.assertEqual([e["drop_points"] for e in out["events"]], [10, 4, 10])
        deep, shallow, _ = out["events"]
        self.assertEqual(deep["start"], (START + timedelta(seconds=deep["offset_s"])).isoformat())
        self.assertEqual(deep["end"], (START + timedelta(
            seconds=deep["offset_s"] + deep["duration_s"])).isoformat())
        self.assertEqual((deep["nadir_spo2"], deep["recovered"], deep["posture_at_start"],
                          deep["posture_at_recovery"], deep["next_posture_change"]),
                         (86, True, "BACK", "BACK", None))
        end = shallow["offset_s"] + shallow["duration_s"]
        self.assertEqual(shallow["posture_at_recovery"], "BACK")
        self.assertEqual(shallow["next_posture_change"], {"to": "RIGHT", "seconds_after_end": TURN - end})

    def test_a_turn_during_a_dip_shows_at_recovery(self):
        dip = self.call("get_desat_events", session_id=1)["events"][0]
        turn = dip["offset_s"] + 5
        write(self.csv, ["BACK"] * turn + ["LEFT"] * (len(O2) - turn))
        dip = self.call("get_desat_events", session_id=1)["events"][0]
        self.assertEqual((dip["posture_at_start"], dip["posture_at_recovery"], dip["next_posture_change"]),
                         ("BACK", "LEFT", None))

    def test_a_dip_cut_off_by_a_gap_has_no_recovery_posture(self):
        o2 = [96] * 600 + [94, 90] + [88] * 20 + [0] * 700
        self.edit(lambda lib: lib.add("d", "CMS50F", START + timedelta(days=5),
                                      [(o, 60 if o else 0) for o in o2]))
        write(self.dir / "positions" / "q.csv", ["LEFT"] * len(o2), START_MS + 5 * 86_400_000)
        event, = self.call("get_desat_events", session_id=3)["events"]
        self.assertEqual((event["recovered"], event["posture_at_start"], event["posture_at_recovery"]),
                         (False, "LEFT", None))

    def test_desat_filters_and_limit_keep_the_deepest(self):
        def offsets(**kw):
            out = self.call("get_desat_events", session_id=1, **kw)
            return out["matching"], [e["offset_s"] for e in out["events"]]
        _, (a, b, c) = offsets()
        self.assertEqual(offsets(min_drop=5), (2, [a, c]))
        self.assertEqual(offsets(posture="BACK"), (2, [a, b]))
        self.assertEqual(offsets(posture="LEFT"), (0, []))
        self.assertEqual(offsets(limit=2), (3, [a, c]))
        self.fails("min_drop must be at least 3", "get_desat_events", session_id=1, min_drop=2)

    def test_waveform_rows_and_missing_readings(self):
        gap = O2.index(0)
        out = self.call("slice_waveform", session_id=1, start_s=gap - 1, end_s=gap + 1)
        when = [(START + timedelta(seconds=gap + i)).isoformat() for i in (-1, 0)]
        self.assertEqual(out["columns"], ["offset_s", "local_time", "spo2", "pulse", "posture"])
        self.assertEqual(out["rows"], [[gap - 1, when[0], 96, 60, "RIGHT"],
                                       [gap, when[1], None, None, "RIGHT"]])
        self.assertFalse(out["truncated"])

    def test_waveform_is_capped_and_can_be_continued(self):
        for step in (1, 4):
            out = self.call("slice_waveform", session_id=1, start_s=10, end_s=99999, step_s=step)
            self.assertEqual(len(out["rows"]), agent_tools.MAX_POINTS)
            self.assertEqual((out["truncated"], out["next_start_s"]), (True, 10 + 600 * step))
            self.assertEqual(out["rows"][1][0], 10 + step)
        exact = self.call("slice_waveform", session_id=1, start_s=0, end_s=600)
        self.assertEqual((len(exact["rows"]), exact["truncated"]), (600, False))
        tail = self.call("slice_waveform", session_id=1, start_s=len(O2) - 5, end_s=99999)
        self.assertEqual((len(tail["rows"]), tail["end_s"], tail["next_start_s"]), (5, len(O2), None))
        self.assertIsNone(tail["rows"][-1][4])

    def test_a_coarse_waveform_still_states_the_lowest_reading(self):
        out = self.call("slice_waveform", session_id=1, start_s=1199, end_s=1300, step_s=60)
        self.assertGreater(min(r[2] for r in out["rows"]), 86)
        self.assertEqual(out["min_spo2_in_range"], 86)

    def test_waveform_bad_ranges(self):
        self.fails("greater than start_s", "slice_waveform", session_id=1, start_s=5, end_s=5)
        self.fails("past the end", "slice_waveform", session_id=1, start_s=len(O2), end_s=99999)
        self.fails("at least 0", "slice_waveform", session_id=1, start_s=-1, end_s=5)

    def test_compare_sessions(self):
        out = self.call("compare_sessions", session_ids=[2, 1])
        self.assertEqual([s["session_id"] for s in out["sessions"]], [1, 2])
        self.assertEqual([s["avg_spo2"] for s in out["sessions"]][1], 97)
        self.assertEqual([p["posture"] for p in out["by_posture"]], ["BACK", "RIGHT", None])
        self.assertEqual([s["session_id"] for s in out["by_posture"][0]["sessions"]], [1])
        self.fails("2 to 30", "compare_sessions", session_ids=[1])
        self.fails("not repeat", "compare_sessions", session_ids=[1, 1])

    def test_doctor_brief(self):
        text = self.call("generate_doctor_brief", session_ids=[2, 1])["markdown"]
        self.assertTrue(text.startswith("# Overnight pulse oximetry: personal self-tracking summary\n"))
        for words in ("not a diagnosis", "## All recordings together", "## 1 Jan 2025, 23:00 to",
                      "- Position BACK: ", "Dips of 3 or more points: 2 (", analysis.DIP_DEFINITION):
            self.assertIn(words, text)
        self.assertLess(text.index("## 1 Jan"), text.index("## 3 Jan"))
        self.assertNotIn("private", text)
        self.assertTrue(text.isascii())
        alone = self.call("generate_doctor_brief", session_ids=[2])["markdown"]
        self.assertNotIn("osition", alone)
        self.assertNotIn("All recordings together", alone)

    def test_a_session_without_positions(self):
        for tool in ("get_session_summary", "get_posture_correlation"):
            out = self.call(tool, session_id=2)
            self.assertEqual((out["position"]["paired"], out["postures"]), (False, []))
        self.assertIsNone(self.call("slice_waveform", session_id=2, start_s=0, end_s=1)["rows"][0][4])
        self.assertEqual(self.call("get_desat_events", session_id=2)["events"], [])
        self.fails("No position recording", "get_desat_events", session_id=2, posture="BACK")

    def test_unusable_position_files_give_the_reason(self):
        self.link(path=self.dir / "gone.csv")
        out = self.call("get_posture_correlation", session_id=1)
        self.assertIn("Can't read", out["position"]["reason"])
        self.link(path=self.csv, offset_s=999_999)
        out = self.call("get_posture_correlation", session_id=1)
        self.assertIn("no positions during", out["position"]["reason"])

    def test_a_session_without_any_reading(self):
        self.edit(lambda lib: lib.add("d", "CMS50F", START + timedelta(days=9), [(0, 0)] * 700))
        self.assertIsNone(self.call("get_session_summary", session_id=3)["oximetry"]["min_spo2_at"])
        self.assertIn("No usable readings",
                      self.call("generate_doctor_brief", session_ids=[1, 3])["markdown"])

    def test_unknown_sessions(self):
        for name, args in (("get_session_summary", {}), ("get_posture_correlation", {}),
                           ("get_desat_events", {}), ("slice_waveform", {"start_s": 0, "end_s": 9})):
            self.fails("No session with id 99", name, session_id=99, **args)
        for name in ("compare_sessions", "generate_doctor_brief"):
            self.fails("No session with id 99", name, session_ids=[1, 99])


class Registry(Data):
    def test_argument_checks(self):
        self.fails("needs the argument session_id", "get_session_summary")
        self.fails("needs the argument session_id", "get_session_summary", session_id=None)
        self.fails("no argument 'sid'", "get_session_summary", sid=1)
        for bad in ("1", True, 1.5, [1]):
            self.fails("whole number", "get_session_summary", session_id=bad)
        self.fails("one of BACK", "get_desat_events", session_id=1, posture="back")
        self.fails("must be a list", "compare_sessions", session_ids=1)
        self.fails("Unknown tool", "drop_tables")
        with self.assertRaisesRegex(ToolError, "JSON object"):
            call_tool("list_sessions", [1], self.path)
        # null for an optional argument means "not given", and 1.0 is an integer
        self.assertEqual(self.call("get_desat_events", session_id=1.0, posture=None)["session_id"], 1)

    def test_specs_describe_the_same_tools(self):
        mcp, openai = agent_tools.mcp_tool_specs(), agent_tools.openai_tool_specs()
        self.assertEqual([t["name"] for t in mcp], NAMES)
        self.assertEqual([t["function"]["name"] for t in openai], NAMES)
        for m, o in zip(mcp, openai):
            self.assertEqual(o["type"], "function")
            self.assertEqual(o["function"]["parameters"], m["inputSchema"])
            self.assertTrue(m["annotations"]["readOnlyHint"])
            schema = m["inputSchema"]
            self.assertLessEqual(set(schema["required"]), set(schema["properties"]))
        json.dumps([mcp, openai])

    def test_nothing_is_created_or_changed(self):
        before = self.path.read_bytes(), sorted(self.dir.rglob("*"))
        for name, args in (("list_sessions", {}), ("get_session_summary", {"session_id": 1}),
                           ("generate_doctor_brief", {"session_ids": [1, 2]})):
            call_tool(name, args, self.path)
        self.assertEqual((self.path.read_bytes(), sorted(self.dir.rglob("*"))), before)
        missing = self.dir / "new" / "library.db"
        with self.assertRaisesRegex(ToolError, "no library"):
            call_tool("list_sessions", {}, missing)
        self.assertFalse(missing.parent.exists())
        lib = Library(self.path, read_only=True)
        self.addCleanup(lib.close)
        with self.assertRaisesRegex(Exception, "readonly"):
            lib.delete(1)

    def test_odd_library_files(self):
        self.edit(lambda lib: lib.db.execute("DROP TABLE position_links"))
        self.assertTrue(self.call("get_posture_correlation", session_id=1)["position"]["paired"])
        odd = self.dir / "a #1 100%?.db" if os.name != "nt" else self.dir / "a #1 100%.db"
        odd.write_bytes(self.path.read_bytes())
        self.assertEqual(call_tool("list_sessions", {}, odd)["matching"], 2)
        odd.write_bytes(b"not a database" * 100)
        with self.assertRaisesRegex(ToolError, "Can't read the library"):
            call_tool("list_sessions", {}, odd)


def request(method, msg_id=1, **params):
    return {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}


class Protocol(Data):
    def send(self, *lines):
        """Serve these messages (objects or raw bytes) and return the replies."""
        data = b"".join((m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n" for m in lines)
        out = io.BytesIO()
        mcp_server.serve(io.BytesIO(data), out, self.path)
        self.assertTrue(not out.getvalue() or out.getvalue().endswith(b"\n"))
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_initialize_negotiates_the_version(self):
        for asked, got in (("2024-11-05", "2024-11-05"), ("2025-06-18", "2025-06-18"),
                           ("1999-01-01", "2025-11-25"), (["x"], "2025-11-25")):
            reply, = self.send(request("initialize", protocolVersion=asked))
            self.assertEqual(reply["result"]["protocolVersion"], got)
        self.assertEqual(reply["result"]["capabilities"], {"tools": {}})
        self.assertEqual(reply["result"]["serverInfo"]["name"], "cms50-manager")

    def test_ping_list_and_notifications(self):
        replies = self.send({"jsonrpc": "2.0", "method": "notifications/initialized"}, b"  ",
                            {"jsonrpc": "2.0", "method": "notifications/unheard_of"},
                            {"jsonrpc": "2.0", "id": 5, "result": {}},
                            request("ping", "a"), request("tools/list", 2))
        self.assertEqual(replies[0], {"jsonrpc": "2.0", "id": "a", "result": {}})
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], NAMES)
        self.assertEqual(len(replies), 2)

    def test_tools_call(self):
        reply, = self.send(request("tools/call", name="get_desat_events",
                                   arguments={"session_id": 1, "min_drop": 5}))
        content, = reply["result"]["content"]
        self.assertEqual((reply["result"]["isError"], content["type"]), (False, "text"))
        self.assertEqual(json.loads(content["text"]),
                         self.call("get_desat_events", session_id=1, min_drop=5))
        reply, = self.send(request("tools/call", name="list_sessions"))
        self.assertFalse(reply["result"]["isError"])

    def test_tool_failures_are_results_the_model_can_read(self):
        for args, words in (({}, "needs the argument"), ({"session_id": 99}, "No session"),
                            ([1], "JSON object")):
            reply, = self.send(request("tools/call", name="get_session_summary", arguments=args))
            self.assertTrue(reply["result"]["isError"])
            self.assertIn(words, reply["result"]["content"][0]["text"])

    def test_a_crashing_tool_does_not_end_the_server(self):
        def crash(lib):
            raise RuntimeError("bug")
        TOOLS["crash"] = agent_tools.Tool(
            "crash", "", {"type": "object", "properties": {}, "required": []}, crash)
        self.addCleanup(TOOLS.pop, "crash")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            first, second = self.send(request("tools/call", name="crash"), request("ping"))
        self.assertTrue(first["result"]["isError"])
        self.assertIn("RuntimeError: bug", err.getvalue())
        self.assertEqual(second["result"], {})

    def test_protocol_errors(self):
        for message, code, msg_id in (
                (b"{nope", -32700, None), (b"\xff\xfe", -32700, None), (b"[" * 100_000, -32700, None),
                (b"7", -32600, None), (b"[]", -32600, None),
                ({"id": 3, "method": "ping"}, -32600, 3),
                ({"jsonrpc": "2.0", "id": 3}, -32600, 3),
                ({"jsonrpc": "2.0", "id": None, "method": "ping"}, -32600, None),
                (request("server/discover", 4), -32601, 4),       # newer clients then fall back
                ({"jsonrpc": "2.0", "id": 6, "method": "ping", "params": [1]}, -32602, 6),
                (request("tools/call", 7, name="nope"), -32602, 7),
                (request("tools/call", 8), -32602, 8)):
            with self.subTest(message=message[:20] if isinstance(message, bytes) else message):
                bad, ping = self.send(message, request("ping", 99))
                self.assertEqual((bad["error"]["code"], bad["id"]), (code, msg_id))
                self.assertEqual(ping["id"], 99)

    def test_batch(self):
        reply, = self.send([request("ping", 1), {"jsonrpc": "2.0", "method": "notifications/x"},
                            request("ping", 2)])
        self.assertEqual([r["id"] for r in reply], [1, 2])
        self.assertEqual(self.send([{"jsonrpc": "2.0", "method": "notifications/x"}]), [])

    def test_as_a_subprocess_one_message_at_a_time(self):
        root = str(Path(__file__).parents[1])
        with subprocess.Popen(
                [sys.executable, "-m", "cms50mgr", "mcp", "--data-dir", str(self.dir)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=self.dir, env={**os.environ, "PYTHONPATH": root}) as p:
            def ask(message):
                p.stdin.write(json.dumps(message).encode() + b"\n")
                p.stdin.flush()
                return json.loads(p.stdout.readline())["result"]
            self.assertIn("protocolVersion", ask(request("initialize", protocolVersion="2025-06-18")))
            self.assertEqual(len(ask(request("tools/list"))["tools"]), 7)
            got = ask(request("tools/call", name="get_posture_correlation", arguments={"session_id": 1}))
            self.assertEqual(json.loads(got["content"][0]["text"]),
                             self.call("get_posture_correlation", session_id=1))
            rest, err = p.communicate(timeout=30)
        self.assertEqual((rest, p.returncode), (b"", 0))
        self.assertIn(b"library.db", err)


class Query(Data):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def query(self, *argv):
        code, out, err = self.run_cli("query", *argv, "--data-dir", str(self.dir))
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)

    def test_flags_and_json_give_the_same_result(self):
        want = self.call("get_desat_events", session_id=1, min_drop=5, posture="BACK")
        self.assertEqual(self.query("get_desat_events", "--session-id", "1", "--min-drop", "5",
                                    "--posture", "BACK"), want)
        self.assertEqual(self.query("get_desat_events", "--args",
                                    '{"session_id": 1, "min_drop": 5, "posture": "BACK"}'), want)

    def test_every_tool_runs(self):
        one, two = ("--session-id", "1"), ("--session-ids", "1", "2")
        for name, flags in zip(NAMES, ((), one, one, one, (*one, "--start-s", "0", "--end-s", "5"),
                                       two, two)):
            self.assertTrue(self.query(name, *flags))

    def test_ways_to_name_the_library(self):
        want = self.call("list_sessions")
        for argv in (["--library", str(self.path), "query", "list_sessions"],
                     ["query", "--data-dir", str(self.dir), "list_sessions"]):
            code, out, _ = self.run_cli(*argv)
            self.assertEqual((code, json.loads(out)), (0, want))
        with self.assertRaises(SystemExit):
            self.run_cli("--library", "x.db", "query", "list_sessions", "--data-dir", "y")

    def test_list_shows_the_schemas(self):
        code, out, _ = self.run_cli("query", "--list")
        self.assertEqual((code, json.loads(out)["tools"]), (0, agent_tools.mcp_tool_specs()))

    def test_help_can_be_printed(self):
        for name in NAMES:
            with self.assertRaises(SystemExit) as e:
                self.run_cli("query", name, "--help")
            self.assertEqual(e.exception.code, 0)

    def test_errors_leave_stdout_empty(self):
        for argv, words in ((("get_session_summary", "--session-id", "99"), "No session"),
                            (("get_session_summary",), "needs the argument"),
                            (("get_session_summary", "--args", "{"), "not valid JSON"),
                            (("get_session_summary", "--args", "[]"), "JSON object"),
                            (("get_session_summary", "--args", "{}", "--session-id", "1"), "not both"),
                            ((), "Name a tool")):
            code, out, err = self.run_cli("--library", str(self.path), "query", *argv)
            self.assertEqual((code, out), (1, ""))
            self.assertIn(words, err)


if __name__ == "__main__":
    unittest.main()
