"""The window on a synthetic library, off screen. Skipped without a display."""

import tempfile
import tkinter as tk
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from cms50mgr import gui
from cms50mgr.store import Library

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
