"""The window on a synthetic library, off screen. Skipped without a display."""

import os
import stat
import tempfile
import threading
import time
import tkinter as tk
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from cms50mgr import copilot, gui, protocol, service
from cms50mgr.copilot_panel import DISCLAIMER, parse_markdown
from cms50mgr.protocol import DeviceSession, OximeterError
from cms50mgr.store import ClockSet, Library

from fakes import Clock, FakeOximeter, make_session
from test_copilot import NO_KEYS, FakeServer, calls, says
from test_positions import HEADER, load_like_oscar, row, write as write_positions

DIP = [94, 92, 90, 88, 87] + [86] * 20 + [88, 91, 94]
O2 = ([96] * 600 + DIP) * 4 + [96] * 600 + [0] * 30 + [96] * 600


class WindowCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        path = Path(tmp.name) / "lib.db"
        lib = Library(path)
        for day in range(2):
            lib.add("d", "CMS50F", datetime(2025, 1, 1, 23) + timedelta(days=day),
                    [(o, 60 if o else 0) for o in O2])
        lib.close()
        cls.dir = Path(tmp.name)
        (cls.dir / "positions").mkdir()
        newest = datetime(2025, 1, 2, 23)              # only this session has positions
        write_positions(cls.dir / "positions" / "pos.csv",
                        ["BACK"] * 2000 + ["LEFT"] * (len(O2) - 2100),
                        round(newest.timestamp() * 1000))
        try:
            cls.root = tk.Tk()
        except tk.TclError as e:
            raise unittest.SkipTest(str(e))
        with mock.patch.object(gui, "find_ports", return_value=[]):
            cls.app = gui.App(cls.root, path)
        cls.addClassCleanup(cls.app._close)
        cls.root.geometry("1180x760-5000-5000")
        cls.chart = cls.app.chart

    def setUp(self):
        self.app.lib_tree.selection_set(next(iter(self.app.sessions)))   # the newest
        self.root.update()
        self.chart.show(self.chart.session, self.chart.dips)             # whole view, nothing selected

    def x(self, second):
        return int(self.chart._x(second))

    def click(self, x, button=1, to=None):
        c = self.chart
        c.event_generate(f"<ButtonPress-{button}>", x=x, y=60)
        if to is not None:
            c.event_generate(f"<B{button}-Motion>", x=to, y=60)
        c.event_generate(f"<ButtonRelease-{button}>", x=x if to is None else to, y=60)
        self.root.update()


class Window(WindowCase):
    def test_step_through_dips(self):
        self.assertEqual(len(self.chart.dips), 4)
        for direction, expected in ((1, 0), (1, 1), (-1, 0), (-1, 3)):
            self.chart.step_dip(direction)
            self.assertEqual(self.chart.selected, expected)
        self.assertIn("Dip 4 of 4", self.app.dip_var.get())
        self.chart.whole_night()
        self.chart.selected = None
        self.chart.step_dip(-1)                         # from the end of the view
        self.assertEqual(self.chart.selected, 3)

    def test_click_selects_and_clears(self):
        self.click(self.x(615))
        self.assertEqual(self.chart.selected, 0)
        self.click(self.x(3000))
        self.assertIsNone(self.chart.selected)

    def test_drag_zooms_right_drag_pans_double_click_resets(self):
        c = self.chart
        self.click(self.x(1000), to=self.x(3000))
        self.assertAlmostEqual(c.v0, 1000, delta=10)
        self.assertAlmostEqual(c.v1, 3000, delta=10)
        before = c.v0
        self.click(400, button=3, to=300)
        self.assertGreater(c.v0, before)
        x = self.x((c.v0 + c.v1) / 2)
        self.click(x)
        self.click(x)                                   # Tk turns this into a double-click
        self.assertEqual((c.v0, c.v1), (0, len(O2)))

    def test_refresh_keeps_selection_and_zoom(self):
        oldest = min(self.app.sessions, key=lambda i: self.app.sessions[i].start)
        self.app.lib_tree.selection_set(oldest)
        self.root.update()
        self.chart.step_dip(1)
        view = self.chart.v0, self.chart.v1
        self.app.lib.update(int(oldest), notes="a note")
        self.app.refresh_library()
        self.root.update()
        self.assertEqual(self.app.lib_tree.selection(), (oldest,))
        self.assertEqual((self.chart.v0, self.chart.v1), view)
        self.assertIn("a note", self.app.stats_var.get())

    def test_every_zoom_level_draws(self):
        for a, b in ((0, len(O2)), (500, 1200), (590, 660), (2300, 2800)):
            self.chart._set_view(a, b)
            self.chart.redraw()
            self.chart.event_generate("<Motion>", x=300, y=60)
        shown, dips = self.chart.session, self.chart.dips
        self.chart.show(None, [])
        self.assertEqual(self.app.dip_var.get(), "")
        self.chart.show(shown, dips)

    def test_report_covers_all_or_the_selected_sessions(self):
        self.app.report()
        self.app.lib_tree.selection_set(list(self.app.sessions))
        self.root.update()
        self.app.report()
        windows = [w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)]
        self.assertEqual([w.title() for w in windows], ["Doctor report: 2 recordings"] * 2)
        for w in windows:
            w.destroy()

    # ----- sleep position -----
    def select(self, newest):
        pick = max if newest else min
        self.app.lib_tree.selection_set(pick(self.app.sessions, key=lambda i: self.app.sessions[i].start))
        self.root.update()

    def table(self):
        return [w["text"] for w in self.app.posture_table.winfo_children() if isinstance(w, gui.ttk.Label)]

    def reset_positions(self):
        self.app.lib.set_position_link(self.chart.session.id, gui.PositionLink())
        self.app._load_positions()

    def test_position_strip_is_on_the_chart_time_axis(self):
        self.select(newest=True)
        c = self.chart
        self.assertEqual(c.posture_runs, [(0, 2000, "BACK"), (2000, len(O2) - 100, "LEFT")])
        for view in ((0, len(O2)), (1900, 2100)):
            c._set_view(*view)
            c.redraw()
            boxes = [c.coords(i) for i in c.find_withtag("posture") if c.type(i) == "rectangle"]
            self.assertAlmostEqual(boxes[0][2], c._x(2000), places=3)
            self.assertAlmostEqual(boxes[1][0], c._x(2000), places=3)
        for second, words in ((1950, "BACK"), (2050, "LEFT")):
            c.event_generate("<Motion>", x=self.x(second), y=60)
            self.assertIn(words, " ".join(c.itemcget(i, "text") for i in c.find_withtag("hover")
                                          if c.type(i) == "text"))
        self.assertIn("BACK", self.table())
        self.assertIn(gui.NO_POSITION, self.table())

    def test_session_without_positions(self):
        self.select(newest=False)
        self.assertEqual((self.chart.postures, self.table()), ([], []))
        self.assertEqual(str(self.app.btn_somnopose["state"]), "disabled")
        self.assertIn("No file in", self.app.position_var.get())

    def test_shift_and_flip_are_applied_and_remembered(self):
        self.select(newest=True)
        self.addCleanup(self.reset_positions)
        self.app.offset_var.set("-500")
        self.app.apply_position_settings()
        self.app.flip_box.invoke()
        self.assertEqual(self.chart.posture_runs[:2], [(0, 1500, "STOMACH"), (1500, len(O2) - 600, "RIGHT")])
        self.select(newest=False)
        self.assertEqual((self.app.offset_var.get(), self.app.flip_var.get()), ("0", False))
        self.select(newest=True)
        self.assertEqual((self.app.offset_var.get(), self.app.flip_var.get()), ("-500", True))
        self.app.offset_var.set("soon")
        self.app.apply_position_settings()
        self.assertEqual(self.app.offset_var.get(), "-500")

    def test_a_stale_phone_clock_is_pointed_out(self):
        self.select(newest=True)
        self.addCleanup(self.reset_positions)
        self.assertEqual(self.app.position_clock_var.get(), "")
        self.assertFalse(self.app.position_clock.winfo_ismapped())
        start = round(self.chart.session.start.timestamp() * 1000)
        stale = self.dir / "stale.csv"
        stale.write_text("\n".join([HEADER + ",sync_age_s"] + [
            f"{row(start + 1000 * i, 'BACK', 1000 * i)},{40 * 3600 + i}" for i in range(900)]) + "\n")
        self.app._set_position_link(gui.PositionLink(path=stale))
        self.root.update()
        self.assertTrue(self.app.position_clock.winfo_ismapped())
        self.assertIn("last synced 40 h earlier", self.app.position_clock_var.get())
        self.assertIn("Shift position by", self.app.position_clock_var.get())
        self.assertEqual(self.chart.posture_runs, [(0, 900, "BACK")])       # still shown
        self.reset_positions()
        self.root.update()
        self.assertFalse(self.app.position_clock.winfo_ismapped())

    def test_choosing_a_file_by_hand(self):
        self.select(newest=True)
        self.addCleanup(self.reset_positions)
        other = write_positions(self.dir / "other.csv", ["STOMACH"] * 900,
                                round(self.chart.session.start.timestamp() * 1000))
        with mock.patch.object(gui.filedialog, "askopenfilename", return_value=str(other)):
            self.app.btn_pos_file.invoke()
        self.assertEqual(self.chart.posture_runs, [(0, 900, "STOMACH")])
        other.unlink()
        self.app._load_positions()
        self.assertIn("Can't read", self.app.position_var.get())
        self.app.btn_pos_auto.invoke()
        self.assertEqual(self.chart.posture_runs[0], (0, 2000, "BACK"))
        bad = self.dir / "bad.csv"
        bad.write_text("x")
        with mock.patch.object(gui.filedialog, "askopenfilename", return_value=str(bad)), \
                mock.patch.object(gui.messagebox, "showerror") as shown:
            self.app.btn_pos_file.invoke()
        self.assertIn("not a Position Logger file", shown.call_args[0][1])
        self.assertEqual(self.chart.posture_runs[0], (0, 2000, "BACK"))

    def test_one_click_somnopose_export(self):
        self.select(newest=True)
        self.app.btn_somnopose.invoke()
        out, = (self.dir / "exports").glob("somnopose_*.csv")
        (loaded,), dropped = load_like_oscar(out.read_text())
        self.assertEqual((len(loaded), dropped), (len(O2) - 100, 0))
        self.assertIn(str(out), self.app.status_var.get())

    def test_jump_marks_a_second_and_selects_its_dip(self):
        c = self.chart
        c.jump_to(615)
        self.assertEqual((c.v0, c.v1, c.marked, c.selected), (315, 915, 615, 0))
        line = next(i for i in c.find_withtag("mark") if c.type(i) == "line")
        self.assertAlmostEqual(c.coords(line)[0], c._x(615.5), places=3)
        self.assertIn("23:10:15", [c.itemcget(i, "text") for i in c.find_withtag("mark") if c.type(i) == "text"])
        c.jump_to(5)                                    # at the start: same width, off center
        self.assertEqual((c.v0, c.v1, c.selected), (0, 600, None))
        self.assertIn("23:00:05: SpO₂ 96%, pulse 60, not in a dip", self.app.dip_var.get())
        gap = O2.index(0)
        c.jump_to(gap)
        self.assertIn("no reading", self.app.dip_var.get())
        c.jump_to(len(O2))                              # outside: ignored
        self.assertEqual(c.marked, gap)
        self.click(self.x(gap + 100))
        self.assertIsNone(c.marked)
        self.assertEqual(c.find_withtag("mark"), ())

    def test_button_errors_are_shown(self):
        with mock.patch.object(gui.messagebox, "showerror") as shown, \
                mock.patch.object(gui.traceback, "print_exception"):
            self.root.after(0, lambda: 1 / 0)
            self.root.update()
        self.assertIn("ZeroDivisionError", shown.call_args[0][1])


class ClockBannerCase(WindowCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.forget)
        self.now = datetime.now().replace(microsecond=0)

    def forget(self):
        self.app.info = None
        self.app._update_clock_banner()
        self.app.lib.db.execute("DELETE FROM clock_sets")
        self.app.lib.db.commit()

    def wait(self):
        end = time.monotonic() + 10
        while self.app.busy:
            self.assertLess(time.monotonic(), end, "timed out")
            self.root.update()
            time.sleep(0.01)
        self.root.update()

    def banner(self):
        """The text of the banner, or None while it's hidden."""
        return self.app.clock_var.get() if self.app.clock_banner.winfo_ismapped() else None


class ClockBanner(ClockBannerCase):
    def read(self, ahead_s):
        """Click Read oximeter with a recording that starts `ahead_s` seconds from now."""
        info = service.DeviceInfo("COMX", "CMS50F", "CONTEC", "dev", "user", [
            DeviceSession(0, self.now + timedelta(seconds=ahead_s), 60)], self.now)
        with mock.patch.object(service, "read_device", return_value=info):
            self.app.btn_read.invoke()
            self.wait()

    def set_on(self, when):
        self.app.lib.record_clock_set("dev", ClockSet(when, frozenset()))

    def test_hidden_until_there_is_a_reason(self):
        self.assertIsNone(self.banner())
        self.set_on(self.now - timedelta(days=1))
        self.read(-3600)
        self.assertIsNone(self.banner())
        self.set_on(self.now - timedelta(days=8))
        self.read(-3600)
        self.assertIn("was last set from this app on", self.banner())
        self.read(600)
        self.assertIn("at least 0:10:00 ahead", self.banner())

    def test_one_click_sets_the_clock(self):
        self.read(600)

        def sync(port, lib, expected):
            lib.record_clock_set("dev", ClockSet(self.now, frozenset(s.start for s in self.app.info.sessions)))
            return self.now
        with mock.patch.object(service, "sync_clock", side_effect=sync) as called, \
                mock.patch.object(gui.messagebox, "askyesno") as asked:
            self.app.btn_banner_clock.invoke()
            self.assertEqual(str(self.app.btn_banner_clock["state"]), "disabled")
            self.wait()
        called.assert_called_once_with("COMX", self.app.lib, self.app.info)
        asked.assert_not_called()
        self.assertIsNone(self.banner())
        self.assertIn("Check the oximeter's clock", self.app.status_var.get())

    def test_the_banner_stays_if_setting_fails(self):
        self.read(600)
        with mock.patch.object(service, "sync_clock", side_effect=OximeterError("off")), \
                mock.patch.object(gui.messagebox, "showerror") as shown, \
                mock.patch.object(gui.traceback, "print_exc"):
            self.app.btn_banner_clock.invoke()
            self.wait()
        shown.assert_called_once()
        self.assertIsNotNone(self.banner())
        self.assertEqual(str(self.app.btn_banner_clock["state"]), "normal")

    def test_the_toolbar_button_still_asks(self):
        with mock.patch.object(service, "sync_clock") as called, \
                mock.patch.object(gui.messagebox, "askyesno", return_value=False) as asked:
            self.app.btn_clock.invoke()
        asked.assert_called_once()
        called.assert_not_called()


class ClockBannerPorts(ClockBannerCase):
    """Two simulated oximeters. The banner's button may write only to the one it's about."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self.list_ports)
        self.written = []                       # port of each command that sets a clock
        self.clock = Clock()                    # so that timeouts pass without waiting
        self.devices = {"COM1": self.device(600), "COM2": self.device(1200)}
        for target, new in ((protocol.serial, {"Serial": lambda port, *a, **kw: self.connect(port)}),
                            (protocol, {"time": self.clock})):
            patcher = mock.patch.multiple(target, **new)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.list_ports("COM1", "COM2")

    def device(self, ahead_s):
        return FakeOximeter([(self.now + timedelta(seconds=ahead_s), make_session(90))])

    def connect(self, port):
        fake = self.devices[port]
        write = type(fake).write

        def spy(pkt):
            if pkt[2] in (protocol.CMD_SET_DATE, protocol.CMD_SET_TIME):
                self.written.append(port)
            write(fake, pkt)
        fake.write = spy
        fake.clock = self.clock
        return fake

    def list_ports(self, *ports):
        with mock.patch.object(gui, "find_ports", return_value=[(p, "USB serial", True) for p in ports]):
            self.app.refresh_ports()
        self.root.update()

    def choose(self, index):
        self.app.port_box.current(index)
        self.app.port_box.event_generate("<<ComboboxSelected>>")
        self.root.update()

    def read_port(self):
        self.app.btn_read.invoke()
        self.wait()

    def click(self):
        self.app.btn_banner_clock.invoke()
        self.wait()

    def test_another_port_clears_the_banner_and_is_never_written(self):
        self.read_port()
        self.assertIn("at least", self.banner())
        self.choose(1)
        self.assertIsNone(self.banner())
        self.click()                            # as if the click was already on its way
        self.assertEqual(self.written, [])
        self.assertIn("Clock not set", self.app.status_var.get())
        self.app._show_device(self.app.info)    # as after deleting a session
        self.choose(0)
        self.assertIsNone(self.banner())        # needs a new reading
        self.read_port()
        self.assertIsNotNone(self.banner())
        self.click()
        self.assertEqual(set(self.written), {"COM1"})
        self.assertIsNone(self.banner())

    def test_refreshing_the_ports(self):
        self.read_port()
        self.list_ports("COM1", "COM2")
        self.assertIsNotNone(self.banner())     # still the same port
        self.list_ports("COM2")
        self.assertIsNone(self.banner())
        self.list_ports("COM1")
        self.read_port()
        self.assertIsNotNone(self.banner())
        self.list_ports()
        self.assertIsNone(self.banner())
        self.assertEqual(self.written, [])

    def test_the_port_is_changed_during_the_reading(self):
        self.app.btn_read.invoke()
        self.choose(1)
        self.wait()
        self.assertEqual(self.app.info.port, "COM1")
        self.assertIsNone(self.banner())
        self.click()
        self.assertEqual(self.written, [])

    def test_another_oximeter_on_the_same_port(self):
        self.read_port()
        self.devices["COM1"] = self.device(1200)       # reports the same device ID
        self.click()
        self.assertEqual(self.written, [])
        self.assertIsNone(self.banner())
        self.assertIn("Clock not set", self.app.status_var.get())
        self.assertIsNone(self.app.lib.clock_set(self.app.info.key))

    def test_another_model_with_the_same_id_and_no_recordings(self):
        self.devices["COM1"] = FakeOximeter([])
        self.read_port()
        self.assertEqual((self.app.info.model, self.app.info.device_id), ("CMS50F", "0000108"))
        self.assertIn("never been set", self.banner())
        self.devices["COM1"] = FakeOximeter([])
        self.devices["COM1"].model = b"CMS50D"
        self.click()
        self.assertEqual(self.written, [])
        self.assertIsNone(self.banner())
        self.assertIn("Clock not set", self.app.status_var.get())
        self.assertIsNone(self.app.lib.clock_set("0000108"))
        with mock.patch.object(gui.messagebox, "showwarning") as untested:
            self.read_port()                    # the new one gets a banner of its own
        untested.assert_called_once()
        self.assertEqual((self.app.info.model, self.app.info.device_id), ("CMS50D", "0000108"))
        self.click()
        self.assertEqual(set(self.written), {"COM1"})


class CopilotPanel(WindowCase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, NO_KEYS)
        env.start()
        self.addCleanup(env.stop)
        self.app._load_positions()                      # chart.show in setUp drops them
        self.panel = self.app.copilot
        self.addCleanup(self.reset)
        if not self.panel.shown:
            self.app.btn_copilot.invoke()
        self.root.update()

    def reset(self):
        self.panel.new_chat()
        self.panel.settings = copilot.Settings()
        self.panel.path.unlink(missing_ok=True)
        if self.panel.dialog and self.panel.dialog.win.winfo_exists():
            self.panel.dialog.close()

    def serve(self, *script, **kw):
        self.server = FakeServer(self, *script, **kw)
        self.panel.settings = copilot.Settings(self.server.url, "m")
        return self.server

    def wait(self, done):
        end = time.monotonic() + 10
        while not done():
            self.assertLess(time.monotonic(), end, "timed out")
            self.root.update()
            time.sleep(0.01)

    def answered(self):
        self.wait(lambda: self.panel.token is None)
        return self.shown()

    def shown(self):
        return self.panel.text.get("1.0", "end")

    def say(self, text):
        self.panel.entry.insert("1.0", text)
        self.panel.btn_send.invoke()

    def select_session(self, iid):
        self.app.lib_tree.selection_set(iid)
        self.root.update()

    def link_texts(self):
        t = self.panel.text
        r = [str(i) for i in t.tag_ranges("time")]
        return [t.get(a, b) for a, b in zip(r[::2], r[1::2])]

    def click_link(self, n):
        t = self.panel.text
        t.see(f"t{n}.first")
        self.root.update()
        x, y, w, h = t.bbox(f"t{n}.first")
        for event in ("<Motion>", "<ButtonPress-1>", "<ButtonRelease-1>"):
            t.event_generate(event, x=x + w // 2, y=y + h // 2)
        self.root.update()

    def test_toggle(self):
        self.assertTrue(self.panel.frame.winfo_ismapped())
        self.assertIn(str(self.panel.frame), self.app.body.panes())
        self.chart.jump_to(615)
        self.app.btn_copilot.invoke()
        self.root.update()
        self.assertFalse(self.panel.frame.winfo_ismapped())
        self.assertEqual(len(self.app.body.panes()), 1)
        self.app.btn_copilot.invoke()
        self.root.update()
        self.assertTrue(self.panel.frame.winfo_ismapped())
        self.assertEqual((self.chart.v0, self.chart.marked), (315, 615))       # the chart keeps its view

    def test_disclaimer_is_visible(self):
        def labels(w):
            return ([w] if isinstance(w, tk.Label) else []) + [x for c in w.winfo_children() for x in labels(c)]
        label, = [w for w in labels(self.panel.frame) if w["text"] == DISCLAIMER]
        self.assertIn("Not a diagnosis", DISCLAIMER)
        font, one_line = label["font"], label.winfo_reqheight()
        self.addCleanup(label.configure, font=font)
        for size in (8, 12, 18):                        # wider fonts or a higher DPI wrap instead of being cut off
            label.configure(font=("Segoe UI", size))
            self.root.update()
            self.assertTrue(label.winfo_ismapped())
            self.assertLessEqual(label.winfo_reqwidth(), label.winfo_width(), size)
            self.assertLessEqual(label.winfo_reqheight(), label.winfo_height(), size)
        self.assertGreater(label.winfo_height(), one_line)

    def test_a_dated_range_links_to_one_session(self):
        first, second = sorted(self.app.sessions, key=lambda i: self.app.sessions[i].start)
        self.select_session(second)
        for link in ("–", " to "):
            self.serve(says(f"From 2025-01-01 23:10:00{link}23:11:00."))
            self.panel.new_chat()
            self.say("When?")
            self.answered()
            self.assertEqual(list(self.panel.links.values()), [(int(first), 600), (int(first), 660)])
            self.click_link(1)
            self.assertEqual((self.chart.session.id, self.chart.marked), (int(first), 660))
            self.select_session(second)

    def test_times_in_an_answer_jump_to_the_chart(self):
        self.serve(calls(("get_desat_events", {"session_id": 2})),
                   says("## Dip\n- **23:10:15** lowest, for 0:00:20\n- at 2025-01-01T23:20:00\n- not at 12:00:00"))
        self.say("Where is it?")
        text = self.answered()
        self.assertIn("Where is it?", text)
        self.assertIn("Looked up: get_desat_events", text)
        self.assertNotIn("**", text)
        self.assertEqual(self.link_texts(), ["23:10:15", "2025-01-01T23:20:00"])
        self.click_link(0)
        c = self.chart
        self.assertEqual((c.v0, c.v1, c.marked, c.selected), (315, 915, 615, 0))
        newest = c.session.id
        self.click_link(1)                              # the full date of the other session
        self.assertNotEqual(c.session.id, newest)
        self.assertEqual((c.v0, c.v1, c.marked), (900, 1500, 1200))
        self.assertEqual(self.app.lib_tree.selection(), (str(c.session.id),))
        self.click_link(0)                              # back to the session the question was about
        self.assertEqual((c.session.id, c.marked), (newest, 615))

    def test_link_to_a_deleted_session(self):
        self.app.jump_to(99, 5)
        self.assertIn("no longer in the library", self.app.status_var.get())
        self.assertIsNone(self.chart.marked)

    def test_quick_actions_use_the_session_and_the_zoom(self):
        self.assertEqual(list(self.panel.quick), ["Analyze worst dip", "Back vs Side comparison",
                                                  "Summarize visible window", "Draft doctor brief"])
        sid = self.chart.session.id
        for zoom, words in ((None, "the whole session"), ((500, 1300), "start_s 500, end_s 1300")):
            for name, button in self.panel.quick.items():
                self.serve(says("ok"))
                if zoom:
                    self.chart._set_view(*zoom)
                button.invoke()
                self.answered()
                question = self.server.chats[0]["messages"][-1]["content"]
                self.assertIn(f"session_id {sid},", question)
                self.assertIn(words, question)
                self.assertIn(name, self.shown())

    def test_quick_action_with_nothing_to_ask(self):
        self.serve(says("ok"))
        self.chart._set_view(0, 500)
        self.panel.quick["Analyze worst dip"].invoke()
        self.assertIn("No dips of 3 or more points", self.shown())
        self.app.lib_tree.selection_set(min(self.app.sessions, key=lambda i: self.app.sessions[i].start))
        self.root.update()
        self.panel.quick["Back vs Side comparison"].invoke()
        self.assertIn("No sleep-position recording is paired", self.shown())
        self.assertEqual(self.server.requests, [])

    def test_follow_up_questions_carry_the_conversation(self):
        self.serve(says("First answer."), says("Second answer."))
        self.say("First?")
        self.answered()
        self.say("Second?")
        self.answered()
        sent = self.server.chats[1]["messages"]
        self.assertEqual([m["role"] for m in sent], ["system", "user", "assistant", "user"])
        self.assertEqual(sent[2]["content"], "First answer.")
        self.panel.btn_copy.invoke()
        self.assertEqual(self.root.clipboard_get(), "Second answer.")
        self.panel.btn_clear.invoke()
        self.assertEqual((self.panel.history, self.link_texts()), ([], []))
        self.assertNotIn("Second", self.shown())

    def test_window_stays_alive_while_waiting_and_cancel_works(self):
        arrived, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.serve(lambda body: (arrived.set(), release.wait(20)) and says("late"))
        self.say("Slow?")
        self.wait(arrived.is_set)
        self.assertIn("Thinking…", self.panel.status_var.get())
        self.assertEqual(self.panel.btn_send["text"], "Cancel")
        self.assertEqual({str(b["state"]) for b in self.panel.quick.values()}, {"disabled"})
        self.chart.step_dip(1)                          # the rest of the window still works
        self.assertEqual(self.chart.selected, 0)
        self.panel.btn_send.invoke()
        self.assertIsNone(self.panel.token)
        self.assertEqual((self.panel.btn_send["text"], self.panel.status_var.get()), ("Send", ""))
        release.set()
        for _ in range(20):
            self.root.update()
            time.sleep(0.01)
        self.assertIn("Cancelled.", self.shown())
        self.assertNotIn("late", self.shown())
        self.assertEqual(self.panel.history, [])

    def test_activity_names_the_lookup(self):
        seen = []
        self.serve(calls(("get_desat_events", {"session_id": 1})), says("ok"))
        trace = self.panel.status_var.trace_add("write", lambda *a: seen.append(self.panel._step))
        self.addCleanup(self.panel.status_var.trace_remove, "write", trace)
        self.say("Dips?")
        token = self.panel.token
        self.panel._on_step(token, "get_desat_events")
        self.assertEqual(self.panel._step, "Looking up dips")
        self.panel._on_step(copilot.Token(), "slice_waveform")       # of an earlier question
        self.assertEqual(self.panel._step, "Looking up dips")
        self.answered()
        self.assertTrue(seen)

    def test_errors_are_shown_in_the_panel(self):
        self.serve((401, {"error": {"message": "API key required"}}))
        with mock.patch.object(gui.messagebox, "showerror") as box:
            self.say("Hello?")
            self.assertIn("needs an API key", self.answered())
        box.assert_not_called()
        self.assertEqual(self.panel.history, [])
        self.assertTrue(self.panel.text.tag_ranges("error"))

    # ----- settings -----
    def test_settings_are_tested_saved_and_loaded(self):
        server = self.serve(says("ok"), models=("b", "a"))
        self.panel.btn_settings.invoke()
        d = self.panel.dialog
        self.assertEqual(d.key_box["show"], "•")
        d.url_var.set(server.url + "/")
        d.model_var.set("")
        d.key_var.set("secret")
        d.btn_test.invoke()
        self.wait(lambda: str(d.btn_test["state"]) == "normal")
        self.assertIn("lists 2 models. Choose one", d.result_var.get())
        self.assertEqual(tuple(d.model_box["values"]), ("a", "b"))
        self.assertEqual(server.requests[0][1]["Authorization"], "Bearer secret")
        self.assertFalse(self.panel.path.exists())      # testing doesn't save
        d.model_var.set("a")
        d.btn_save.invoke()
        self.assertFalse(d.win.winfo_exists())
        self.assertEqual(self.panel.path, self.dir / "copilot.json")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.panel.path.stat().st_mode), 0o600)
        expected = copilot.Settings(server.url, "a", "secret")
        self.assertEqual((self.panel.settings, copilot.load_settings(self.panel.path)), (expected, expected))
        self.assertIn("a, 127.0.0.1", self.panel.server_var.get())
        self.assertNotIn("secret", self.panel.server_var.get())

    def test_settings_problems_are_shown_in_the_dialog(self):
        self.panel.open_settings()
        d = self.panel.dialog
        d.url_var.set("nonsense")
        for button in (d.btn_test, d.btn_save):
            d.result_var.set("")
            button.invoke()
            self.assertIn("must look like", d.result_var.get())
        self.assertFalse(self.panel.path.exists())
        d.url_var.set(self.serve(says("ok")).url)
        d.model_var.set("other")
        d.btn_test.invoke()
        self.wait(lambda: str(d.btn_test["state"]) == "normal")
        self.assertIn("other isn't one of them", d.result_var.get())

    def run_test(self, dialog):
        dialog.btn_test.invoke()
        self.wait(lambda: dialog.token is None)

    def test_a_key_stays_with_its_server_in_the_dialog(self):
        a, b = FakeServer(self, says("a")), FakeServer(self, says("b"))
        with mock.patch.dict(os.environ, {"OMLX_API_KEY": "env-a"}):
            for key, use_env, header in (("key-a", False, "Bearer key-a"), ("", True, "Bearer env-a")):
                self.panel.apply_settings(copilot.Settings(a.url, "m", key, use_env))
                self.panel.open_settings()
                d = self.panel.dialog
                self.run_test(d)
                self.assertEqual(a.requests[-1][1]["Authorization"], header)
                d.url_var.set(b.url)
                self.assertEqual((d.key_var.get(), d.env_var.get(), tuple(d.model_box["values"])), ("", False, ()))
                self.run_test(d)                          # before saving
                self.assertIn("lists 1 model", d.result_var.get())
                d.url_var.set(a.url + "/")              # back: its own key again
                self.assertEqual((d.key_var.get(), d.env_var.get()), (key, use_env))
                d.url_var.set("")                       # nothing valid on the way
                d.url_var.set(b.url)
                d.btn_save.invoke()
                self.say("Hello?")
                self.answered()
                self.assertEqual([h["Authorization"] for _, h, _ in b.requests], [None, None])
                self.assertNotIn("key-a", self.panel.path.read_text())
                b.requests.clear()

    def test_another_server_gets_nothing_of_the_conversation(self):
        a, b = FakeServer(self, says("Private answer.")), FakeServer(self, says("From B."))
        self.panel.apply_settings(copilot.Settings(a.url, "m"))
        self.say("Private question?")
        self.answered()
        self.panel.apply_settings(copilot.Settings(a.url, "other-model"))
        self.assertEqual(len(self.panel.history), 2)    # the same server keeps it
        self.panel.apply_settings(copilot.Settings(b.url, "m"))
        self.assertEqual(self.panel.history, [])
        self.assertIn("New conversation", self.shown())
        self.say("New question?")
        self.answered()
        sent, = b.chats
        self.assertEqual([m["role"] for m in sent["messages"]], ["system", "user"])
        self.assertNotIn("Private", str(sent))

    def test_changing_the_server_cancels_a_running_question(self):
        arrived, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        a = FakeServer(self, lambda body: (arrived.set(), release.wait(20)) and says("late answer"))
        b = FakeServer(self, says("From B."))
        self.panel.apply_settings(copilot.Settings(a.url, "m"))
        self.say("Private question?")
        self.wait(arrived.is_set)
        token = self.panel.token
        self.panel.apply_settings(copilot.Settings(b.url, "m"))
        self.assertTrue(token.cancelled)
        self.assertIsNone(self.panel.token)
        # An answer that was already queued when the server changed:
        self.panel._answered(token, "Private question?", copilot.Reply("late answer", "m", [], []), None)
        release.set()
        self.say("New question?")
        self.answered()
        self.assertNotIn("late answer", self.shown())
        self.assertNotIn("Private", str(b.chats))
        self.assertEqual(len(self.panel.history), 2)

    def test_editing_the_address_drops_a_running_test(self):
        arrived, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(settings, token):                      # finishes although it was cancelled
            arrived.set()
            release.wait(20)
            return ["stale-model"]
        self.panel.open_settings()
        d = self.panel.dialog
        with mock.patch.object(copilot, "list_models", slow):
            d.btn_test.invoke()
            self.wait(arrived.is_set)
            token = d.token
            d.url_var.set("http://localhost:9/v1")
            self.assertTrue(token.cancelled)
            self.assertEqual(str(d.btn_test["state"]), "normal")
            with mock.patch.object(d, "_tested", wraps=d._tested) as finished:
                release.set()
                self.wait(lambda: finished.called)
        self.assertEqual((tuple(d.model_box["values"]), d.model_var.get(), d.result_var.get()), ((), "", ""))

    def test_unencrypted_addresses(self):
        self.panel.open_settings()
        d = self.panel.dialog
        d.url_var.set("http://example.com/v1")
        for button in (d.btn_test, d.btn_save):
            d.result_var.set("")
            button.invoke()
            self.assertIn("Use an https:// address", d.result_var.get())
        self.assertFalse(self.panel.path.exists())
        self.assertEqual(d.notice_var.get(), "")
        d.url_var.set("http://sourdough.local:8000/v1")
        self.assertIn("Not encrypted", d.notice_var.get())
        d.btn_save.invoke()                             # a notice, not an obstacle
        self.assertIn("Not encrypted", self.panel.server_var.get())
        self.panel.apply_settings(copilot.Settings("https://sourdough.local:8000/v1"))
        self.assertNotIn("Not encrypted", self.panel.server_var.get())

    def test_an_internet_address_is_pointed_out(self):
        self.panel.apply_settings(copilot.Settings("https://openrouter.ai/api/v1", "m"))
        self.assertIn("sent over the internet", self.panel.server_var.get())


class Text(unittest.TestCase):
    def test_markdown(self):
        self.assertEqual(parse_markdown("# Head\n\n\nA **b** `c`\n- x\n  2. y\n---\n2 ** 3"), [
            ("heading", "Head", []), ("gap", "", []), ("body", "A b c", [(2, 3, "bold"), (4, 5, "code")]),
            ("bullet", "•\tx", []), ("bullet2", "2.\ty", []), ("body", "2 ** 3", [])])

    def test_stats_line_points_out_an_early_end(self):
        def text(o2):
            s = gui.Session(1, "d", "CMS50F", datetime(2025, 1, 1, 23), [(o, 60 if o else 0) for o in o2])
            return gui.stats_text(s, gui.analysis.analyze(s).stats)
        self.assertIn("no readings after 00:00:00", text([96] * 3600 + [0] * 3600))
        self.assertNotIn("no readings after", text([96] * 3600 + [0] * 60))
        self.assertIn("80% or lower: 0:00:10", text([96] * 300 + [80] * 10))
        self.assertIn("0:00:00 of", text([0] * 100))


if __name__ == "__main__":
    unittest.main()
