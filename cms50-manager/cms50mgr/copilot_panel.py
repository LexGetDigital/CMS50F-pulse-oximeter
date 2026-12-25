"""The Copilot side panel: a conversation whose clock times are links to the chart.

The window (gui.App) owns the chart and the library; copilot.py talks to the
model. Requests run in a worker thread and report through App.events, so only
the main thread touches Tk.
"""

from __future__ import annotations

import re
import threading
import time
import tkinter as tk
import traceback
from tkinter import ttk
from typing import TYPE_CHECKING, Callable, Optional

from . import copilot
from .copilot import CopilotError, Reply, Settings
from .store import Session

if TYPE_CHECKING:
    from .gui import App

FONT = "Segoe UI"
INK, MUTED, LINE = "#1f2937", "#6b7280", "#e5e7eb"
PANEL, PAPER = "#f8fafc", "white"
ACCENT, ACCENT_DARK, ACCENT_SOFT = "#2563eb", "#1d4ed8", "#eff6ff"
ERROR, ERROR_SOFT, WARN = "#b91c1c", "#fef2f2", "#b45309"
DISCLAIMER = "Not a diagnosis. Check figures against the chart; ask your doctor."
INTRO = ("Ask about the recording on the chart, or start with a button above.\n"
         "Times in the answers are links: click one to see that moment on the chart.")
PLACES = {"computer": "on this computer", "network": "on your network"}
STEPS = {"list_sessions": "Listing sessions", "get_session_summary": "Reading the session summary",
         "get_posture_correlation": "Comparing positions", "get_desat_events": "Looking up dips",
         "slice_waveform": "Reading the waveform", "compare_sessions": "Comparing sessions",
         "generate_doctor_brief": "Preparing the brief"}


def lan_notice(s: Settings) -> str:
    return ("Not encrypted: others on your network could read what is sent."
            if s.place == "network" and not s.encrypted else "")


def parse_markdown(text: str) -> list[tuple[str, str, list[tuple[int, int, str]]]]:
    """The little Markdown that models write, as (line style, plain text, bold
    and code spans) per line. Anything else stays as written."""
    lines = []
    for raw in text.splitlines():
        style, line = "body", raw.rstrip()
        if not line:
            if lines and lines[-1][0] != "gap":
                lines.append(("gap", "", []))
            continue
        if m := re.match(r"\s*#{1,6}\s+(.*?)\s*#*$", line):
            style, line = "heading", m[1]
        elif re.fullmatch(r"\s*([-*_])(\s*\1){2,}", line):
            continue                               # a horizontal rule
        elif m := re.match(r"(\s*)[-*+]\s+(.*)", line):
            style, line = ("bullet2" if len(m[1]) >= 2 else "bullet"), "•\t" + m[2]
        elif m := re.match(r"(\s*)(\d+[.)])\s+(.*)", line):
            style, line = ("bullet2" if len(m[1]) >= 2 else "bullet"), f"{m[2]}\t{m[3]}"
        plain, spans, at = "", [], 0
        for m in re.finditer(r"\*\*(.+?)\*\*|`([^`]+)`", line):
            plain += line[at:m.start()]
            inner = m[1] or m[2]
            spans.append((len(plain), len(plain) + len(inner), "bold" if m[1] else "code"))
            plain, at = plain + inner, m.end()
        lines.append((style, plain + line[at:], spans))
    return lines


class CopilotPanel:
    WIDTH = 390

    def __init__(self, master, app: "App") -> None:
        self.app = app
        self.shown = False
        self.history: list[dict] = []
        self.token: Optional[copilot.Token] = None       # of the running question
        self.last_reply = ""
        self.links: dict[str, tuple[int, int]] = {}      # text tag -> (session id, second)
        self.dialog: Optional[SettingsDialog] = None
        self._tick_id: Optional[str] = None
        self.path = copilot.config_path(app.lib.path)
        problem = ""
        try:
            self.settings = copilot.load_settings(self.path)
        except CopilotError as e:
            self.settings, problem = Settings(), str(e)

        self.frame = tk.Frame(master, background=PANEL, width=self.WIDTH, highlightthickness=1,
                              highlightbackground=LINE, highlightcolor=LINE)
        self.frame.pack_propagate(False)
        self._build()
        self._reset_transcript()
        if problem:
            self._note(problem, "error")

    # ---------- layout ----------
    def _button(self, parent, text: str, command: Callable, primary: bool = False, **kw) -> tk.Button:
        colors = (dict(background=ACCENT, foreground="white", activebackground=ACCENT_DARK,
                       activeforeground="white", highlightbackground=ACCENT) if primary else
                  dict(background=PAPER, foreground=INK, activebackground=ACCENT_SOFT,
                       activeforeground=ACCENT_DARK, highlightbackground="#d1d5db"))
        return tk.Button(parent, text=text, command=command, relief="flat", borderwidth=0,
                         highlightcolor=ACCENT, disabledforeground="#9ca3af", font=(FONT, 9), cursor="hand2",
                         **{"padx": 8, "pady": 5, "highlightthickness": 1, **colors, **kw})

    def _flat(self, parent, text: str, command: Callable) -> tk.Button:
        return self._button(parent, text, command, background=PANEL, foreground=ACCENT_DARK,
                            highlightthickness=0, padx=6, pady=2)

    def _build(self) -> None:
        f = self.frame
        head = tk.Frame(f, background=PANEL)
        head.pack(fill="x", padx=(12, 6), pady=(8, 6))
        tk.Label(head, text="Copilot", background=PANEL, foreground=INK, font=(FONT, 12, "bold")).pack(side="left")
        self.btn_settings = self._flat(head, "Copilot Settings…", self.open_settings)
        self.btn_settings.pack(side="right")
        self.btn_clear = self._flat(head, "New chat", self.new_chat)
        self.btn_clear.pack(side="right")
        tk.Frame(f, background=LINE, height=1).pack(fill="x")

        grid = tk.Frame(f, background=PANEL)
        grid.pack(fill="x", padx=12, pady=10)
        self.quick: dict[str, tk.Button] = {}
        for i, name in enumerate(copilot.QUICK_ACTIONS):
            b = self._button(grid, name, lambda name=name: self.quick_action(name))
            b.grid(row=i // 2, column=i % 2, sticky="ew", padx=(0, 3) if i % 2 == 0 else (3, 0),
                   pady=(0, 6) if i < 2 else 0)
            self.quick[name] = b
        grid.columnconfigure((0, 1), weight=1, uniform="quick")

        # From the bottom up, so that only the conversation gives way in a low window.
        foot = tk.Frame(f, background=PANEL)
        foot.pack(side="bottom", fill="x", padx=12, pady=(0, 8))
        self.server_var = tk.StringVar()
        self.server_label = tk.Label(foot, textvariable=self.server_var, background=PANEL, font=(FONT, 8),
                                     anchor="w", justify="left", wraplength=self.WIDTH - 30)
        self.server_label.pack(fill="x")
        self.disclaimer = tk.Label(foot, text=DISCLAIMER, background=PANEL, foreground=MUTED, font=(FONT, 8),
                                   anchor="w", justify="left", wraplength=self.WIDTH - 70)
        self.disclaimer.pack(fill="x")
        for label in (self.server_label, self.disclaimer):       # text widths depend on the fonts and the DPI
            label.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(1, e.width - 8)))

        box = tk.Frame(f, background=PAPER, highlightthickness=1, highlightbackground="#d1d5db",
                       highlightcolor=ACCENT)
        box.pack(side="bottom", fill="x", padx=12, pady=(6, 6))
        self.btn_send = self._button(box, "Send", self.send, primary=True, padx=12)
        self.btn_send.pack(side="right", anchor="s", padx=6, pady=6)
        self.entry = tk.Text(box, height=3, width=10, wrap="word", relief="flat", highlightthickness=0,
                             font=(FONT, 10), foreground=INK, background=PAPER, padx=8, pady=6, undo=True)
        self.entry.pack(side="left", fill="both", expand=True)
        self.entry.bind("<Return>", self._return)
        self.entry.bind("<KP_Enter>", self._return)

        status = tk.Frame(f, background=PANEL)
        status.pack(side="bottom", fill="x", padx=12)
        self.status_var = tk.StringVar()
        tk.Label(status, textvariable=self.status_var, background=PANEL, foreground=ACCENT_DARK,
                 font=(FONT, 9), anchor="w").pack(side="left", pady=2)
        self.btn_copy = self._flat(status, "Copy answer", self.copy_reply)
        self.btn_copy.pack(side="right")

        middle = tk.Frame(f, background=PAPER, highlightthickness=1, highlightbackground=LINE,
                          highlightcolor=LINE)
        middle.pack(fill="both", expand=True)
        bar = ttk.Scrollbar(middle, orient="vertical")
        bar.pack(side="right", fill="y")
        t = self.text = tk.Text(middle, wrap="word", relief="flat", highlightthickness=0, background=PAPER,
                                foreground=INK, font=(FONT, 10), padx=0, pady=8, width=10, height=5,
                                cursor="arrow", yscrollcommand=bar.set, state="disabled", spacing2=2)
        bar["command"] = t.yview
        t.pack(side="left", fill="both", expand=True)
        t.bind("<Button-1>", lambda e: t.focus_set())      # so that Ctrl+C copies a selection
        side = dict(lmargin1=14, lmargin2=14, rmargin=14)
        t.tag_configure("who", font=(FONT, 8, "bold"), foreground=MUTED, spacing1=12, spacing3=3, **side)
        t.tag_configure("body", spacing3=4, **side)
        t.tag_configure("gap", font=(FONT, 3))
        t.tag_configure("heading", font=(FONT, 10, "bold"), spacing1=6, spacing3=3, **side)
        t.tag_configure("bullet", spacing3=3, lmargin1=18, lmargin2=34, rmargin=14, tabs=(34,))
        t.tag_configure("bullet2", spacing3=3, lmargin1=34, lmargin2=50, rmargin=14, tabs=(50,))
        t.tag_configure("small", font=(FONT, 8), foreground=MUTED, spacing3=3, **side)
        t.tag_configure("user", background=ACCENT_SOFT, lmargincolor=ACCENT_SOFT)
        t.tag_configure("error", background=ERROR_SOFT, foreground=ERROR, lmargincolor=ERROR_SOFT,
                        spacing1=6, spacing3=6, **side)
        t.tag_configure("bold", font=(FONT, 10, "bold"))
        t.tag_configure("code", font="TkFixedFont")
        t.tag_configure("time", foreground=ACCENT_DARK, underline=True)
        t.tag_bind("time", "<Enter>", lambda e: t.configure(cursor="hand2"))
        t.tag_bind("time", "<Leave>", lambda e: t.configure(cursor="arrow"))
        t.tag_bind("time", "<ButtonRelease-1>", self._click_time)
        t.tag_raise("sel")
        self._show_server()
        self._set_busy(False)

    def _show_server(self) -> None:
        s = self.settings
        where = PLACES.get(s.place)
        plain = lan_notice(s)
        text = (f"{s.model or 'Model not chosen'}, {s.host} ({where})" if where else
                f"⚠ {s.host}: readings, session names and notes are sent over the internet")
        self.server_var.set(text + (f"\n⚠ {plain}" if plain else ""))
        self.server_label.configure(foreground=WARN if plain or not where else MUTED)

    # ---------- the conversation on screen ----------
    def _insert(self, *parts) -> None:
        """Append (text, tags) pairs."""
        self.text.configure(state="normal")
        for text, tags in parts:
            self.text.insert("end", text, tags)
        self.text.configure(state="disabled")

    def _reset_transcript(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.tag_delete(*self.links or [""])
        self.links = {}
        self.last_reply = ""
        self.btn_copy.configure(state="disabled")
        self._insert(*[(line + "\n", ("body", "small")) for line in INTRO.splitlines()])

    def _note(self, text: str, style: str = "small") -> None:
        self._insert((text + "\n", (style,)))
        self.text.see("end")

    def _show_question(self, text: str, caption: str) -> None:
        self._insert(("You\n", ("who", "user")), (text + "\n", ("body", "user")))
        if caption:
            self._insert((caption + "\n", ("small", "user")))
        self.text.see("end")

    def _show_reply(self, reply: Reply, session: Optional[Session]) -> None:
        start = self.text.index("end-1c")
        self._insert(("Copilot\n", ("who",)))
        for style, line, spans in parse_markdown(reply.text):
            at = self.text.index("end-1c")
            self._insert((line + "\n", (style,)))
            for a, b, tag in spans:
                self.text.tag_add(tag, f"{at}+{a}c", f"{at}+{b}c")
            for ref in copilot.find_times(line):
                target = self._locate(ref, session)
                if target:
                    name = f"t{len(self.links)}"
                    self.links[name] = target
                    for tag in ("time", name):
                        self.text.tag_add(tag, f"{at}+{ref.start}c", f"{at}+{ref.end}c")
        made = [f"Looked up: {', '.join(dict.fromkeys(reply.tools))}"] if reply.tools else []
        self._note("  ·  ".join(made + [f"Model: {reply.model}"]))
        for note in reply.notes:
            self._note("⚠ " + note)
        self.last_reply = reply.text
        self.btn_copy.configure(state="normal")
        self.text.see("end")
        self.text.update_idletasks()
        self.text.see(start)                     # a long answer is read from its start

    def _locate(self, ref: copilot.TimeRef, session: Optional[Session]) -> Optional[tuple[int, int]]:
        """The session the question was about; for a full date, any session."""
        others = list(self.app.sessions.values()) if ref.day else []
        for s in ([session] if session else []) + others:
            second = ref.locate(s)
            if second is not None:
                return s.id, second
        return None

    def _click_time(self, e) -> None:
        if self.text.tag_ranges("sel"):          # the end of selecting text by dragging
            return
        for tag in self.text.tag_names(f"@{e.x},{e.y}"):
            if tag in self.links:
                self.app.jump_to(*self.links[tag])

    def copy_reply(self) -> None:
        self.app.root.clipboard_clear()
        self.app.root.clipboard_append(self.last_reply)
        self.status_var.set("Answer copied.")

    def new_chat(self) -> None:
        self.cancel()
        self.history = []
        self.status_var.set("")
        self._reset_transcript()

    # ---------- asking ----------
    def _return(self, e):
        if e.state & 0x1:                        # Shift+Enter: a new line
            return None
        if not self.token:
            self.send()
        return "break"

    def send(self) -> None:
        text = self.entry.get("1.0", "end").strip()
        if text and not self.token:
            self.entry.delete("1.0", "end")
            self._ask(text, text)

    def quick_action(self, name: str) -> None:
        if self.token:
            return
        view = self.app.copilot_view()
        if not view:
            self._note("Select a session in the library first.")
            return
        try:
            prompt = copilot.QUICK_ACTIONS[name](view)
        except copilot.NothingToAsk as e:
            self._note(str(e))
            return
        self._ask(name, prompt)

    def _ask(self, shown: str, prompt: str) -> None:
        view = self.app.copilot_view()
        question = f"{view.context()}\n\n{prompt}" if view else prompt
        self._show_question(shown, view.caption() if view else "")
        token = self.token = copilot.Token()
        settings, history, library = self.settings, list(self.history), self.app.lib.path
        session = view.session if view else None
        post = self.app.events.put
        self._started, self._step = time.monotonic(), "Thinking"
        self._set_busy(True)
        self._tick()

        def step(tool: str) -> None:
            post(lambda: self._on_step(token, tool))

        def worker() -> None:
            try:
                reply = copilot.ask(settings, history, question, library, step, token)
            except copilot.Cancelled:
                return                           # cancel() has already updated the panel
            except CopilotError as e:
                error = str(e)
            except Exception as e:  # noqa: BLE001 - surfaced to the user
                traceback.print_exc()
                error = f"{type(e).__name__}: {e}"
            else:
                post(lambda: self._answered(token, question, reply, session))
                return
            post(lambda: self._failed(token, error))

        threading.Thread(target=worker, daemon=True).start()

    def _set_busy(self, busy: bool) -> None:
        for b in self.quick.values():
            b.configure(state="disabled" if busy else "normal")
        if busy:
            self.btn_send.configure(text="Cancel", command=self.cancel)
        else:
            self.btn_send.configure(text="Send", command=self.send)

    def _tick(self) -> None:
        self.status_var.set(f"{self._step}…  {int(time.monotonic() - self._started)} s")
        self._tick_id = self.app.root.after(500, self._tick)

    def _on_step(self, token: copilot.Token, tool: str) -> None:
        if token is self.token:
            self._step = STEPS.get(tool, tool) if tool else "Thinking"

    def _stop(self) -> None:
        self.token = None
        if self._tick_id:
            self.app.root.after_cancel(self._tick_id)
            self._tick_id = None
        self.status_var.set("")
        self._set_busy(False)

    def _answered(self, token: copilot.Token, question: str, reply: Reply, session: Optional[Session]) -> None:
        if token is not self.token:
            return                               # cancelled just as the answer arrived
        self._stop()
        self.history += [{"role": "user", "content": question}, {"role": "assistant", "content": reply.text}]
        self._show_reply(reply, session)

    def _failed(self, token: copilot.Token, error: str) -> None:
        if token is self.token:
            self._stop()
            self._note(error, "error")

    def cancel(self) -> None:
        if self.token:
            self.token.cancel()
            self._stop()
            self._note("Cancelled.")

    def close(self) -> None:
        if self.token:
            self.token.cancel()
            self._stop()

    # ---------- settings ----------
    def open_settings(self) -> None:
        if self.dialog and self.dialog.win.winfo_exists():
            self.dialog.win.lift()
        else:
            self.dialog = SettingsDialog(self)

    def apply_settings(self, settings: Settings) -> None:
        """Save and use the settings. Another address gets nothing of the conversation so far."""
        copilot.save_settings(self.path, settings)
        moved = settings.base_url != self.settings.base_url
        if moved:
            self.cancel()
        self.settings = settings
        if moved and self.history:
            self.history = []
            self._note(f"New conversation: {settings.host} doesn't receive the questions and answers above.")
        self._show_server()


class SettingsDialog:
    def __init__(self, panel: CopilotPanel) -> None:
        self.panel = panel
        s = panel.settings
        self.win = tk.Toplevel(panel.app.root)
        self.win.title("Copilot Settings")
        self.win.transient(panel.app.root)
        self.win.resizable(False, False)
        self.token: Optional[copilot.Token] = None       # of the running test
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        f = ttk.Frame(self.win, padding=16)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        self.url_var = tk.StringVar(value=s.base_url)
        self.model_var = tk.StringVar(value=s.model)
        self.key_var = tk.StringVar(value=s.api_key)
        self.env_var = tk.BooleanVar(value=s.use_env_key)
        self.notice_var = tk.StringVar(value=lan_notice(s))
        self.result_var = tk.StringVar()
        self._origin = s.origin                  # the server that the key fields belong to
        self._keys: dict[str, tuple[str, bool]] = {}     # key fields of the other addresses typed here

        def row(r: int, label: str, widget, hint: str) -> None:
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", padx=(0, 12))
            widget.grid(row=r, column=1, sticky="ew")
            ttk.Label(f, text=hint, foreground=MUTED, font=(FONT, 8), wraplength=430, justify="left").grid(
                row=r + 1, column=1, sticky="w", pady=(2, 10))
        self.url_box = ttk.Combobox(f, textvariable=self.url_var, width=52, values=(
            copilot.DEFAULT_URL, "http://localhost:11434/v1", "https://openrouter.ai/api/v1",
            "https://api.openai.com/v1"))
        row(0, "Base URL", self.url_box,
            "An OpenAI-compatible server. A model on your own computer keeps your recordings there. Any other "
            "address receives the readings, session names and notes that the model looks up. Outside your own "
            "network it must start with https://.")
        ttk.Label(f, textvariable=self.notice_var, foreground=WARN, wraplength=430, justify="left").grid(
            row=2, column=1, sticky="w")
        self.model_box = ttk.Combobox(f, textvariable=self.model_var)
        row(3, "Model", self.model_box, "It must support tool calling. Test the connection to fill this list.")
        self.key_box = ttk.Entry(f, textvariable=self.key_var, show="•")
        row(5, "API key", self.key_box,
            f"Optional, and only for this server: it's cleared if you enter another one. "
            f"Saved in {copilot.CONFIG_NAME} next to the library.")
        self.env_box = ttk.Checkbutton(f, variable=self.env_var,
                                       text="If empty, send this server the key from the environment")
        row(7, "", self.env_box, f"From {' or '.join(copilot.KEY_VARIABLES)}.")
        self.result = ttk.Label(f, textvariable=self.result_var, wraplength=520, justify="left")
        self.result.grid(row=9, column=0, columnspan=2, sticky="w", pady=(0, 10))
        buttons = ttk.Frame(f)
        buttons.grid(row=10, column=0, columnspan=2, sticky="ew")
        self.btn_test = ttk.Button(buttons, text="Test Connection / Fetch Models", command=self.test)
        self.btn_test.pack(side="left")
        self.btn_save = ttk.Button(buttons, text="Save", command=self.save)
        self.btn_save.pack(side="right")
        ttk.Button(buttons, text="Cancel", command=self.close).pack(side="right", padx=6)
        self.url_box.focus_set()
        self.url_var.trace_add("write", self._url_edited)
        for var in (self.key_var, self.env_var):
            var.trace_add("write", self._drop_test)

    def _url_edited(self, *_) -> None:
        """Keep each key with its server: one typed or saved for an address never goes to another."""
        self._drop_test()
        try:
            typed = copilot.make_settings(self.url_var.get())
        except CopilotError:
            typed = None
        self.notice_var.set(lan_notice(typed) if typed else "")
        origin = typed.origin if typed else ""
        if origin == self._origin:
            return
        self._keys[self._origin] = self.key_var.get(), self.env_var.get()
        key, use_env = self._keys.get(origin, ("", False)) if origin else ("", False)
        self._origin = origin
        self.key_var.set(key)
        self.env_var.set(use_env)
        self.model_box["values"] = ()            # the other server's

    def _drop_test(self, *_) -> None:
        """Forget a running test and its result: they're about what the fields said before."""
        if self.token:
            self.token.cancel()
            self.token = None
            self.btn_test["state"] = "normal"
        self.result_var.set("")

    def _say(self, text: str, color: str) -> None:
        self.result_var.set(text)
        self.result.configure(foreground=color)

    def _read(self) -> Optional[Settings]:
        try:
            return copilot.make_settings(self.url_var.get(), self.model_var.get(), self.key_var.get(),
                                         self.env_var.get(), self._origin)
        except CopilotError as e:
            self._say(str(e), ERROR)
            return None

    def test(self) -> None:
        settings = self._read()
        if not settings:
            return
        token = self.token = copilot.Token()
        self.btn_test["state"] = "disabled"
        self._say(f"Asking {settings.host} for its models…", MUTED)
        post = self.panel.app.events.put

        def worker() -> None:
            models, error = [], ""
            try:
                models = copilot.list_models(settings, token)
            except copilot.Cancelled:
                return
            except CopilotError as e:
                error = str(e)
            except Exception as e:  # noqa: BLE001 - surfaced to the user
                traceback.print_exc()
                error = f"{type(e).__name__}: {e}"
            post(lambda: self._tested(token, settings, models, error))

        threading.Thread(target=worker, daemon=True).start()

    def _tested(self, token: copilot.Token, settings: Settings, models: list[str], error: str) -> None:
        if token is not self.token:
            return                               # the dialog was closed or its fields edited
        self.token = None
        self.btn_test["state"] = "normal"
        if error:
            self._say(error, ERROR)
            return
        self.model_box["values"] = models
        if len(models) == 1 and not self.model_var.get().strip():
            self.model_var.set(models[0])
        text = f"{settings.host} answered and lists {len(models)} model{'' if len(models) == 1 else 's'}."
        model = self.model_var.get().strip()
        if model and model not in models:
            self._say(f"{text} {model} isn't one of them.", WARN)
        else:
            self._say(text + ("" if model else " Choose one."), "#15803d")

    def save(self) -> None:
        settings = self._read()
        if not settings:
            return
        try:
            self.panel.apply_settings(settings)
        except OSError as e:
            self._say(f"Can't save {self.panel.path}: {e.strerror}", ERROR)
            return
        self.close()

    def close(self) -> None:
        if self.token:
            self.token.cancel()
            self.token = None
        self.win.destroy()
