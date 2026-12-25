"""The window on a synthetic library, off screen. Skipped without a display."""

import tempfile
import tkinter as tk
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from cms50mgr import gui
from cms50mgr.store import Library

from test_positions import load_like_oscar, write as write_positions

DIP = [94, 92, 90, 88, 87] + [86] * 20 + [88, 91, 94]
O2 = ([96] * 600 + DIP) * 4 + [96] * 600 + [0] * 30 + [96] * 600


class Window(unittest.TestCase):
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
        self.assertEqual(self.chart.posture_runs[:2], [(0, 1500, "BACK"), (1500, len(O2) - 600, "RIGHT")])
        self.select(newest=False)
        self.assertEqual((self.app.offset_var.get(), self.app.flip_var.get()), ("0", False))
        self.select(newest=True)
        self.assertEqual((self.app.offset_var.get(), self.app.flip_var.get()), ("-500", True))
        self.app.offset_var.set("soon")
        self.app.apply_position_settings()
        self.assertEqual(self.app.offset_var.get(), "-500")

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

    def test_button_errors_are_shown(self):
        with mock.patch.object(gui.messagebox, "showerror") as shown, \
                mock.patch.object(gui.traceback, "print_exception"):
            self.root.after(0, lambda: 1 / 0)
            self.root.update()
        self.assertIn("ZeroDivisionError", shown.call_args[0][1])


class Text(unittest.TestCase):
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
