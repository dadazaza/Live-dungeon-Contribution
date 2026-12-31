#!/usr/bin/env python3
"""
bitcraft_overlay.py - in-game overlay for the BitCraft contribution tracker.

Put this file in the SAME folder as bitcraft_discover.py, then run:

    python bitcraft_overlay.py

Needs: Python 3.9+ with tkinter (included in the normal Windows installer)
       and:  pip install websockets

SETUP  (normal window): type a character name and press Find, pick the
       character (its region fills in), then press Start.
OVERLAY (after Start): a small frameless, semi-transparent window that stays on
       top of other windows. Drag it anywhere. Header buttons:
         Setup  - back to the setup window (or right-click anywhere on the overlay)
         Lock   - click-through: mouse clicks pass to the game (Windows only). The button turns
                  into a gold Unlock button, which stays clickable (the overlay accepts a click only
                  while the pointer is on it). Resting the pointer on it for a second also unlocks.
         A- / A+  smaller / bigger text        X  - quit
       Opacity and the number of ranking rows are set in Setup.

The game must run in BORDERLESS / WINDOWED mode; overlays can't draw on top of
true exclusive fullscreen.

Your settings are remembered in %APPDATA%\\BitCraftTracker\\settings.json.
"""
import asyncio
import json
import os
import queue
import threading
import time
import types
import tkinter as tk

import bitcraft_discover as bd

HERE = os.path.dirname(os.path.abspath(__file__))
LEGACY_CONFIG_PATH = os.path.join(HERE, "bitcraft_overlay.json")  # older versions saved here
CONFIG_PATH = os.path.join(bd.app_data_dir(), "settings.json")
TITLE = f"BitCraft Tracker v{bd.__version__}"

BG, PANEL, FG, DIM = "#16181d", "#20242c", "#e8eaf0", "#8d93a3"
BLUE, GREEN, GOLD, RED, TRACK = "#4aa3ff", "#3ecf8e", "#ffd54a", "#ff6b6b", "#2c313c"
AMBER, PURPLE = "#ffb020", "#b266ff"
FLASH_RED, DARK_RED, ATTACK_GREEN = "#e5252a", "#5c0d10", "#16a34a"   # RUN! banner (flashing) / ATTACK! banner
HP_SEGS = 6            # blocks in a player's health bar
LOOKUP = -1            # pseudo-generation used by name-search results
UNLOCK_DWELL = 1.0     # seconds the pointer must rest on the header to unlock click-through
MAX_FINAL_ROWS = 40


def load_config():
    for path in (CONFIG_PATH, LEGACY_CONFIG_PATH):  # fall back to settings from older versions
        try:
            with open(path) as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def visible_rows(rows, limit):
    """Rows to display: everything if it fits, otherwise the top of the table plus
    a gap marker (None) and YOUR row, so you never lose sight of your own rank."""
    if limit is None or len(rows) <= limit:
        return list(rows)
    me = next((i for i, r in enumerate(rows) if r["me"]), None)
    if me is None or me < limit:
        return list(rows[:limit])
    return list(rows[:max(limit - 2, 1)]) + [None] + [rows[me]]


def hp_state(pct, dead):
    """Health colour band: dead (purple), red (<=10%), amber (<50%), green, or None if unknown."""
    if dead:
        return "dead"
    if pct is None:
        return None
    if pct <= 0.10:
        return "red"
    if pct < 0.50:
        return "amber"
    return "green"


def hp_cell(row):
    """The health column for one ranking row as [(text, tag)], always 11 characters wide."""
    state = hp_state(row.get("hp_pct"), row.get("dead"))
    if state is None:
        return [("    --     ", "head")]
    if state == "dead":
        return [("   DEAD    ", "hp_dead")]
    pct = row["hp_pct"]
    filled = max(1, round(pct * HP_SEGS))
    return [("\u2588" * filled, f"hp_{state}"), ("\u2591" * (HP_SEGS - filled), "hp_empty"),
            (f" {pct:>4.0%}", f"hp_{state}")]


def clamp_pos(x, y, screen_w, screen_h, margin=60):
    """Keep at least `margin` px of the window reachable on screen."""
    return (max(-margin * 4, min(int(x), screen_w - margin)),
            max(0, min(int(y), screen_h - margin)))


WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x00080000, 0x00000020
WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x00000080


def _ex_style(win, add=0, remove=0, alpha=None):
    """Windows only: change extended style bits of a Tk window. Only the real top-level window is
    touched (never Tk's inner drawing window, which can end up blank). True if it was applied."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        u = ctypes.windll.user32
        u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        u.GetAncestor.restype = ctypes.c_void_p
        u.GetParent.argtypes = [ctypes.c_void_p]
        u.GetParent.restype = ctypes.c_void_p
        u.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.GetWindowLongW.restype = ctypes.c_long
        u.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
        u.SetWindowLongW.restype = ctypes.c_long
        u.SetLayeredWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ubyte,
                                                 ctypes.c_ulong]
        win.update_idletasks()
        inner = win.winfo_id()
        hwnd = u.GetAncestor(inner, 2) or u.GetParent(inner)    # 2 = GA_ROOT
        if not hwnd:
            return False
        style = u.GetWindowLongW(hwnd, -20)                      # GWL_EXSTYLE
        u.SetWindowLongW(hwnd, -20, (style | add) & ~remove)
        if alpha is not None:  # a layered window shows nothing until it has an opacity
            u.SetLayeredWindowAttributes(hwnd, 0, max(1, min(255, int(alpha * 255))), 2)  # LWA_ALPHA
        return True
    except Exception:
        return False


def set_click_through(root, enabled, no_activate=False, alpha=None):
    """Make the window ignore the mouse (Windows only); with no_activate it also never takes
    keyboard focus from the game. Pass the window's current opacity as alpha when enabling."""
    extra = (WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW) if no_activate else 0
    if enabled:
        return _ex_style(root, add=WS_EX_LAYERED | WS_EX_TRANSPARENT | extra, alpha=alpha)
    return _ex_style(root, remove=WS_EX_TRANSPARENT | extra)   # leaves Tk's own layered flag alone


class Worker:
    """Runs bd.run_tracker on its own thread and event loop; results come back
    through a queue as (generation, kind, payload). Old generations are ignored."""

    def __init__(self, events):
        self.events = events
        self.gen = 0
        self.thread = None
        self.loop = None
        self.task = None

    def start(self, args):
        self.stop()
        self.gen += 1
        self.thread = threading.Thread(target=self._run, args=(args, self.gen), daemon=True)
        self.thread.start()

    def stop(self):
        if self.thread and self.thread.is_alive() and self.loop and self.task:
            self.loop.call_soon_threadsafe(self.task.cancel)

    def _put(self, gen, kind, payload):
        self.events.put((gen, kind, payload))

    def _run(self, args, gen):
        try:
            asyncio.run(self._main(args, gen))
        except SystemExit as e:  # the tracker uses sys.exit("message") for fatal problems
            self._put(gen, "error", str(e.code) if e.code else "Stopped")
        except Exception as e:
            self._put(gen, "error", f"{type(e).__name__}: {e}")
        finally:
            self._put(gen, "stopped", None)

    async def _main(self, args, gen):
        self.loop = asyncio.get_running_loop()
        self.task = asyncio.current_task()
        try:
            await bd.run_tracker(
                args,
                out=lambda text: self._put(gen, "log", text),
                on_update=lambda tracker: self._put(gen, "snapshot", tracker.snapshot()),
                on_status=lambda text: self._put(gen, "status", text))
        except asyncio.CancelledError:
            pass


class App:
    def __init__(self):
        self.cfg = load_config()
        sel = self.cfg.get("selected")
        self.selected = sel if (isinstance(sel, dict) and sel.get("entity_id")
                                and sel.get("username")) else None
        self.matches = [self.selected] if self.selected else []
        self.lookup_id = 0
        self.scale = min(1.8, max(0.7, float(self.cfg.get("scale", 1.0))))
        self.alpha = min(100, max(30, int(self.cfg.get("opacity", 88))))
        self.overlay_pos = (self.cfg.get("overlay_x"), self.cfg.get("overlay_y"))
        self.mode = "setup"
        self.locked = False
        self.hover_since = None
        self._drag = None
        self._fonted = []   # (widget, base size, weight, family) for text scaling
        self.root = tk.Tk()
        self.root.title(TITLE)
        self.root.configure(bg=BG)
        self.events = queue.Queue()
        self.worker = Worker(self.events)
        self.running = False
        self.error_shown = False
        self.snap = None
        self._fx_area = True       # is the reserved alert strip shown?
        self._boost = False        # overlay forced fully opaque while an alert is up
        self.big = None            # the big centre-of-screen RUN! window (created on first use)
        self._big_shown = False
        self._board_h = 1          # ranking height; only grows during a fight so the window doesn't jump
        self._was_live = False     # was the previous render a fight in progress?
        self._armed = False        # dwell-unlock only counts once the pointer has left the button
        self._passthrough = False  # is the overlay currently letting clicks through?
        self._lock_job = None      # the fast pointer watcher that runs while locked
        self._cover = None         # which banner covers the HUD right now: None, "run" or "attack"
        self._loot_area = False    # is the loot box under the final ranking shown?
        self._last_ui_error = None
        self._last_run_event = 0   # so each RUN alert beeps once
        self._build()
        self._apply_scale()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<ButtonPress-1>", self._drag_start)
        self.root.bind("<B1-Motion>", self._drag_move)
        self.root.bind("<Button-3>", lambda e: self._set_mode("setup") if self.mode == "overlay" else None)
        self.root.after(150, self._poll)
        self.root.after(200, self._tick_fx)

    # ------------------------------------------------------------------ layout
    def _label(self, parent, size=9, weight="normal", **kw):
        kw.setdefault("bg", BG)
        kw.setdefault("fg", FG)
        w = tk.Label(parent, **kw)
        self._fonted.append((w, size, weight, "Segoe UI"))
        return w

    def _entry(self, parent, **kw):
        return tk.Entry(parent, bg=PANEL, fg=FG, insertbackground=FG, relief="flat", **kw)

    def _build(self):
        r = self.root
        # --- header (overlay mode only) ---------------------------------------
        self.header = tk.Frame(r, bg=PANEL)
        self.title_lbl = self._label(self.header, size=8, text=TITLE, fg=DIM, bg=PANEL)
        self.title_lbl.pack(side="left", padx=6)
        self._hdr_buttons = []
        for text, cmd, attr in (("X", self.close, "x_btn"), ("A+", lambda: self._bump_scale(0.1), "up_btn"),
                                ("A-", lambda: self._bump_scale(-0.1), "down_btn"),
                                ("Lock", self._toggle_lock, "lock_btn"),
                                ("Setup", lambda: self._set_mode("setup"), "setup_btn")):
            b = tk.Button(self.header, text=text, command=cmd, bg=PANEL, fg=FG, relief="flat",
                          activebackground=BG, activeforeground=FG, padx=4, pady=0, bd=0)
            self._fonted.append((b, 8, "normal", "Segoe UI"))
            b.pack(side="right", padx=1)
            setattr(self, attr, b)
            self._hdr_buttons.append(b)

        # --- settings (setup mode only) ----------------------------------------
        self.settings = tk.Frame(r, bg=BG)
        top = self.settings
        top.columnconfigure(1, weight=1)
        self._label(top, text="Character", fg=DIM).grid(row=0, column=0, sticky="w", padx=(10, 0), pady=(10, 0))
        start_name = (self.selected or {}).get("username") or self.cfg.get("name", "")
        self.name_var = tk.StringVar(value=start_name)
        self.name_entry = self._entry(top, textvariable=self.name_var, width=22)
        self.name_entry.grid(row=0, column=1, padx=8, pady=(10, 2), sticky="we")
        self.name_entry.bind("<Return>", lambda e: self.toggle())
        self.name_entry.bind("<KeyRelease>", lambda e: self._name_edited())
        self.find_btn = tk.Button(top, text="Find", width=8, command=self.find, bg=PANEL,
                                  fg=FG, relief="flat", activebackground=PANEL)
        self.find_btn.grid(row=0, column=2, padx=(0, 10), pady=(10, 0))

        self.listbox = tk.Listbox(top, height=3, bg=PANEL, fg=FG, selectbackground=GOLD,
                                  selectforeground="#111111", relief="flat",
                                  highlightthickness=0, exportselection=False,
                                  activestyle="none")
        self.listbox.grid(row=1, column=0, columnspan=3, sticky="we", padx=10, pady=4)
        self.listbox.bind("<<ListboxSelect>>", lambda e: self._on_pick())
        for p in self.matches:
            self.listbox.insert("end", self._line(p))
        if self.matches:
            self.listbox.selection_set(0)

        self._label(top, text="Region", fg=DIM).grid(row=2, column=0, sticky="w", padx=(10, 0))
        self.region_var = tk.StringVar(value=str(self.cfg.get("region", bd.DEFAULT_REGION)))
        self.region_box = tk.Spinbox(top, from_=1, to=99, width=6, textvariable=self.region_var,
                                     bg=PANEL, fg=FG, insertbackground=FG, relief="flat",
                                     buttonbackground=PANEL)
        self.region_box.grid(row=2, column=1, sticky="w", padx=8, pady=2)
        self.btn = tk.Button(top, text="Start", width=8, command=self.toggle, bg=BLUE,
                             fg="#0b0d11", relief="flat", activebackground=BLUE)
        self.btn.grid(row=2, column=2, padx=(0, 10))

        self._label(top, text="Ranking rows", fg=DIM).grid(row=3, column=0, sticky="w", padx=(10, 0))
        self.rows_var = tk.StringVar(value=str(self.cfg.get("rows", 12)))
        tk.Spinbox(top, from_=3, to=40, width=6, textvariable=self.rows_var, bg=PANEL, fg=FG,
                   insertbackground=FG, relief="flat", buttonbackground=PANEL).grid(
            row=3, column=1, sticky="w", padx=8, pady=2)
        self.hide_btn = tk.Button(top, text="Overlay", width=8, command=self._back_to_overlay,
                                  bg=PANEL, fg=FG, relief="flat", activebackground=PANEL,
                                  state="disabled")
        self.hide_btn.grid(row=3, column=2, padx=(0, 10))

        self._label(top, text="Opacity", fg=DIM).grid(row=4, column=0, sticky="w", padx=(10, 0))
        self.alpha_scale = tk.Scale(top, from_=30, to=100, orient="horizontal", showvalue=True,
                                    bg=BG, fg=FG, highlightthickness=0, troughcolor=PANEL,
                                    command=self._on_alpha)
        self.alpha_scale.set(self.alpha)
        self.alpha_scale.grid(row=4, column=1, columnspan=2, sticky="we", padx=(8, 10))

        self._label(top, text="Gear to flag", fg=DIM).grid(row=5, column=0, sticky="w", padx=(10, 0))
        self.item_var = tk.StringVar(value=self.cfg.get("item", ""))
        self._entry(top, textvariable=self.item_var, width=22).grid(
            row=5, column=1, columnspan=2, padx=(8, 10), pady=2, sticky="we")

        self.log_var = tk.BooleanVar(value=bool(self.cfg.get("show_log", False)))
        tk.Checkbutton(top, text="Show log", variable=self.log_var, command=self._toggle_log,
                       bg=BG, fg=DIM, selectcolor=PANEL, activebackground=BG,
                       activeforeground=FG).grid(row=6, column=0, sticky="w", padx=6)
        self.hp_var = tk.BooleanVar(value=bool(self.cfg.get("player_hp", True)))
        tk.Checkbutton(top, text="Player health bars", variable=self.hp_var,
                       command=self._redraw, bg=BG, fg=DIM, selectcolor=PANEL,
                       activebackground=BG, activeforeground=FG).grid(
            row=6, column=1, columnspan=2, sticky="w")
        self.fx_var = tk.BooleanVar(value=bool(self.cfg.get("fx", True)))
        tk.Checkbutton(top, text="Enemy alerts (ATTACK NOW / RUN)", variable=self.fx_var,
                       command=self._tick_fx_once, bg=BG, fg=DIM, selectcolor=PANEL,
                       activebackground=BG, activeforeground=FG).grid(
            row=7, column=0, columnspan=3, sticky="w", padx=6)
        self.snd_var = tk.BooleanVar(value=bool(self.cfg.get("fx_sound", True)))
        tk.Checkbutton(top, text="Alert sound", variable=self.snd_var, bg=BG, fg=DIM,
                       selectcolor=PANEL, activebackground=BG, activeforeground=FG).grid(
            row=8, column=0, sticky="w", padx=6)
        self.probe_var = tk.BooleanVar(value=False)
        tk.Checkbutton(top, text="Log all enemy effects (discovery)", variable=self.probe_var,
                       bg=BG, fg=DIM, selectcolor=PANEL, activebackground=BG,
                       activeforeground=FG).grid(row=8, column=1, columnspan=2, sticky="w")
        self.big_var = tk.BooleanVar(value=bool(self.cfg.get("fx_big", True)))
        tk.Checkbutton(top, text="Big RUN! flash in the middle of the screen", variable=self.big_var,
                       bg=BG, fg=DIM, selectcolor=PANEL, activebackground=BG,
                       activeforeground=FG).grid(row=9, column=0, columnspan=3, sticky="w", padx=6)
        self.loot_var = tk.BooleanVar(value=bool(self.cfg.get("loot", True)))
        tk.Checkbutton(top, text="Show loot in the final report", variable=self.loot_var,
                       command=self._update_loot, bg=BG, fg=DIM, selectcolor=PANEL,
                       activebackground=BG, activeforeground=FG).grid(
            row=12, column=0, columnspan=3, sticky="w", padx=6)
        tk.Button(top, text="Open data folder", command=self._open_folder, bg=PANEL, fg=FG,
                  relief="flat", activebackground=PANEL).grid(row=11, column=0, columnspan=2,
                                                              sticky="w", padx=10, pady=(0, 8))
        self.log = tk.Text(top, height=6, width=40, font=("Consolas", 9), bg=PANEL, fg=DIM,
                           borderwidth=0, highlightthickness=0, wrap="word", state="disabled")

        # --- the HUD itself ------------------------------------------------------
        self.body = tk.Frame(r, bg=BG)
        b = self.body
        self.monster = self._label(b, size=13, weight="bold", text="Waiting for a fight...", anchor="w",
                                   height=1)
        self.monster.pack(fill="x", padx=8, pady=(6, 0))
        self.sub = self._label(b, size=9, text="", fg=DIM, anchor="w", height=1)
        self.sub.pack(fill="x", padx=8)

        row = tk.Frame(b, bg=BG)
        row.pack(fill="x", padx=8)
        self._label(row, size=9, text="YOU", fg=DIM).pack(side="left", anchor="s", pady=2)
        self.you = self._label(row, size=24, weight="bold", text="-")
        self.you.pack(side="left", padx=8)
        self.need = self._label(row, size=9, text="", anchor="w", justify="left", height=2)
        self.need.pack(side="left", fill="x", expand=True)

        self.bar = tk.Canvas(b, width=10, height=40, bg=PANEL, highlightthickness=0)
        self.bar.pack(fill="x", padx=8)
        self.bar.bind("<Configure>", lambda e: self._redraw())

        self.hp_label = self._label(b, size=9, text="", fg=DIM, anchor="w", height=1)
        self.hp_label.pack(fill="x", padx=8, pady=(4, 0))
        self.hp_bar = tk.Canvas(b, width=10, height=10, bg=PANEL, highlightthickness=0)
        self.hp_bar.pack(fill="x", padx=8)
        self.hp_bar.bind("<Configure>", lambda e: self._redraw())

        # buff strip: the tracked buffs on the enemy (names + seconds left) and what we are connected to.
        # Fixed height, so the window never changes size when buffs come and go. RUN!/ATTACK! banners
        # cover the whole HUD instead (see self.cover below).
        self.fx_slot = tk.Frame(b, bg=BG, height=52)
        self.fx_slot.pack(fill="x", padx=8, pady=(4, 0))
        self.fx_slot.pack_propagate(False)
        self.fx_lines = [self._label(self.fx_slot, size=10, weight="bold", text="", fg=FG, anchor="w",
                                     height=1) for _ in range(2)]
        self.fx_status = self._label(self.fx_slot, size=8, text="", fg=DIM, anchor="w", height=1)
        for w in (*self.fx_lines, self.fx_status):
            w.pack(fill="x")

        self.board_title = self._label(b, size=9, weight="bold", text="Ranking", anchor="w")
        self.board_title.pack(fill="x", padx=8, pady=(6, 1))
        self.board = tk.Text(b, height=1, width=42, font=("Consolas", 10), bg=PANEL, fg=FG,
                             borderwidth=0, highlightthickness=0, wrap="none", state="disabled")
        self.board.pack(fill="x", padx=8)
        self.board.tag_configure("me", background=GOLD, foreground="#111111",
                                 font=("Consolas", 10, "bold"))
        self.board.tag_configure("head", foreground=DIM)
        for state, colour in (("green", GREEN), ("amber", AMBER), ("red", RED)):
            self.board.tag_configure(f"hp_{state}", foreground=colour, background=PANEL)
        self.board.tag_configure("hp_empty", foreground="#3a404c", background=PANEL)
        self.board.tag_configure("hp_dead", foreground="#ffffff", background=PURPLE)
        self.board.tag_configure("dead_name", foreground=PURPLE)
        self.legend = self._label(b, size=7, text="", fg=DIM, anchor="w", height=1)
        self.legend.pack(fill="x", padx=8)

        # Loot box: sits under the final ranking, fixed size, shown only after a fight
        self.loot_title = self._label(b, size=9, weight="bold", text="Loot received", fg=GOLD,
                                      anchor="w", height=1)
        self.loot_box = tk.Text(b, height=4, width=42, font=("Consolas", 10), bg=PANEL, fg=FG,
                                borderwidth=0, highlightthickness=0, wrap="none", state="disabled")
        self.loot_box.tag_configure("dim", foreground=DIM)
        self.status = self._label(b, size=8, text="Pick a character and press Start", fg=DIM, anchor="w",
                                  height=1)
        self.status.pack(fill="x", padx=8, pady=(4, 6))

        # Alert banner: a green ATTACK! or red RUN! panel placed over the whole HUD (everything under the
        # header) while an alert is active. Built hidden; shown with place() so it sits on top.
        self.cover = tk.Frame(b, bg=ATTACK_GREEN)
        self.cover_big = self._label(self.cover, size=40, weight="bold", text="", bg=ATTACK_GREEN,
                                     fg="#ffffff", anchor="center")
        self.cover_small = self._label(self.cover, size=14, weight="bold", text="", bg=ATTACK_GREEN,
                                       fg="#ffffff", anchor="center", justify="center")
        self.cover_big.place(relx=0.5, rely=0.38, anchor="center")
        self.cover_small.place(relx=0.5, rely=0.68, anchor="center")

        self.settings.pack(side="top", fill="x")
        self.body.pack(side="top", fill="both", expand=True)
        self._toggle_log()

    # ----------------------------------------------------------- text scaling
    def _apply_scale(self):
        s = self.scale
        for widget, size, weight, family in self._fonted:
            widget.config(font=(family, max(7, round(size * s)), weight))
        mono = max(7, round(10 * s))
        self.board.config(font=("Consolas", mono))
        self.loot_box.config(font=("Consolas", mono))
        self.board.tag_configure("me", font=("Consolas", mono, "bold"))
        self.bar.config(height=round(40 * s))
        self.hp_bar.config(height=round(10 * s))
        self._wrap = round(42 * 0.56 * mono * self._px_per_pt() + 16)   # pixel width of the ranking table
        for w in (self.monster, self.sub, self.hp_label, self.status, self.legend, self.fx_status,
                  self.cover_small, self.loot_title, *self.fx_lines):
            w.config(wraplength=self._wrap)
        self.need.config(wraplength=max(120, self._wrap - round(140 * s)))
        self.fx_slot.config(height=round(52 * s))
        self._redraw()

    def _px_per_pt(self):
        try:
            return float(self.root.tk.call("tk", "scaling"))
        except Exception:
            return 96 / 72

    def _bump_scale(self, delta):
        self.scale = round(min(1.8, max(0.7, self.scale + delta)), 2)
        self._apply_scale()

    def _on_alpha(self, value):
        try:
            self.alpha = min(100, max(30, int(float(value))))
        except (TypeError, ValueError):
            return
        if self.mode == "overlay" and not self._boost:
            self.root.attributes("-alpha", self.alpha / 100)

    # -------------------------------------------------------------- modes / drag
    def _set_mode(self, mode):
        if mode == self.mode:
            return
        r = self.root
        if self.mode == "overlay":
            self._set_lock(False)
            x, y = r.winfo_x(), r.winfo_y()
            if isinstance(x, int) and isinstance(y, int):
                self.overlay_pos = (x, y)
        self.mode = mode
        r.withdraw()
        self.status.config(height=1 if mode == "overlay" else 2)
        if mode == "overlay":
            self.settings.pack_forget()
            self.body.pack(side="top", fill="both", expand=True)
            self.header.pack(side="top", fill="x", before=self.body)
            r.overrideredirect(True)
            r.attributes("-topmost", True)
            r.attributes("-alpha", 1.0 if self._boost else self.alpha / 100)
            r.geometry("")
            sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
            if not (isinstance(sw, int) and isinstance(sh, int)):
                sw, sh = 1920, 1080
            x, y = self.overlay_pos
            if x is None or y is None:
                x, y = sw - 420, 60
            r.geometry("+%d+%d" % clamp_pos(x, y, sw, sh))
        else:
            self.header.pack_forget()
            self.body.pack(side="top", fill="both", expand=True)
            self.settings.pack(side="top", fill="x", before=self.body)
            r.overrideredirect(False)
            r.attributes("-topmost", False)
            r.attributes("-alpha", 1.0)
            r.geometry("")
        r.update_idletasks()
        if mode == "setup":  # too tall for this screen? the live view is in the overlay anyway
            rh, sh = r.winfo_reqheight(), r.winfo_screenheight()
            if isinstance(rh, int) and isinstance(sh, int) and rh > sh - 120:
                self.body.pack_forget()
                r.update_idletasks()
        r.deiconify()
        r.update()  # let Windows finish switching between a framed and a frameless window
        r.lift()
        if mode == "setup":
            # come to the front even over a borderless game, without staying on top afterwards
            r.attributes("-topmost", True)
            r.after(300, self._drop_topmost)
            try:
                r.focus_force()
            except Exception:
                pass

    def _drop_topmost(self):
        if self.mode == "setup":
            self.root.attributes("-topmost", False)

    def _back_to_overlay(self):
        if self.running:
            self._set_mode("overlay")

    def _drag_start(self, event):
        if self.mode != "overlay" or self._interactive(event.widget):
            self._drag = None
            return
        self._drag = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _drag_move(self, event):
        if self.mode == "overlay" and self._drag:
            self.root.geometry(f"+{event.x_root - self._drag[0]}+{event.y_root - self._drag[1]}")

    @staticmethod
    def _interactive(widget):
        try:
            return widget.winfo_class() in ("Button", "Entry", "Listbox", "Spinbox", "Scale",
                                            "Checkbutton")
        except Exception:
            return False

    # ------------------------------------------------------------- click-through
    def _toggle_lock(self):
        self._set_lock(not self.locked)

    def _apply_passthrough(self, flag):
        """Let clicks through the overlay (True) or accept them again (False)."""
        if flag:
            ok = set_click_through(self.root, True,
                                   alpha=1.0 if self._boost else self.alpha / 100)
        else:
            ok = set_click_through(self.root, False)
        if ok:
            self._passthrough = flag
        return ok

    def _set_lock(self, on):
        if on == self.locked:
            return
        if not self._apply_passthrough(on):
            if on:
                self.status.config(text="Click-through isn't available here (Windows only)", fg=RED)
            return
        self.locked = on
        self.hover_since = None
        self._armed = False   # a dwell-unlock only counts after the pointer has left the button once
        self._lock_style(on)
        if on and self._lock_job is None:
            self._lock_tick()

    def _lock_style(self, on):
        """Locked: the header shows only a gold Unlock button. Unlocked: the normal buttons."""
        for b in self._hdr_buttons:
            b.pack_forget()
        if on:
            self.lock_btn.pack(side="right", padx=1)
            self.lock_btn.config(text="Unlock", bg=GOLD, fg="#111111", activebackground=GOLD,
                                 activeforeground="#111111")
        else:
            for b in self._hdr_buttons:
                b.pack(side="right", padx=1)
            self.lock_btn.config(text="Lock", bg=PANEL, fg=FG, activebackground=BG,
                                 activeforeground=FG)

    def _lock_tick(self):
        """While locked, watch the pointer often so the Unlock button can be clicked."""
        self._lock_job = None
        if not self.locked:
            return
        try:
            self._watch_lock()
        except Exception as e:
            self._ui_error("lock", e)
        if self.locked:
            self._lock_job = self.root.after(50, self._lock_tick)

    def _watch_lock(self):
        """While locked the overlay lets clicks through, EXCEPT while the pointer is on the Unlock
        button, so the button can be clicked. Resting the pointer on it also unlocks (a backup)."""
        if not self.locked:
            return
        try:
            px, py = self.root.winfo_pointerxy()
            btn = self.lock_btn
            x0, y0 = btn.winfo_rootx(), btn.winfo_rooty()
            x1, y1 = x0 + btn.winfo_width(), y0 + btn.winfo_height()
            slack = 6
            inside = x0 - slack <= px <= x1 + slack and y0 - slack <= py <= y1 + slack
        except (TypeError, ValueError):
            return
        if (not inside) != self._passthrough:
            self._apply_passthrough(not inside)
        if not inside:
            self._armed = True
            self.hover_since = None
        elif not self._armed:
            return
        elif self.hover_since is None:
            self.hover_since = time.monotonic()
        elif time.monotonic() - self.hover_since >= UNLOCK_DWELL:
            self._set_lock(False)

    # --------------------------------------------------------- character picker
    @staticmethod
    def _line(p):
        where = p.get("region")
        state = "online" if p.get("signed_in") else "offline"
        return f"{p['username']}    region {where if where is not None else '?'}    {state}"

    def _region(self):
        """Region box as an int, or None if it isn't a valid number."""
        try:
            value = int(str(self.region_var.get()).strip())
        except ValueError:
            return None
        return value if value >= 1 else None

    def _rows_limit(self):
        try:
            return min(40, max(3, int(str(self.rows_var.get()).strip())))
        except ValueError:
            return 12

    def _name_edited(self):
        """Typing a different name drops the previous selection."""
        if self.selected and (self.name_var.get().strip().lower()
                              != self.selected["username"].lower()):
            self.selected = None
            self.listbox.selection_clear(0, "end")

    def _select(self, p):
        self.selected = {"entity_id": str(p["entity_id"]), "username": p["username"],
                         "region": p.get("region")}
        self.name_var.set(p["username"])
        where = p.get("region")
        if isinstance(where, int) and where >= 1:
            self.region_var.set(str(where))
        self.status.config(text=f"Selected {p['username']} (region {where if where is not None else '?'})",
                           fg=DIM)

    def _on_pick(self):
        sel = self.listbox.curselection()
        if sel and sel[0] < len(self.matches):
            self._select(self.matches[sel[0]])

    def find(self, then_start=False):
        text = self.name_var.get().strip()
        if not text:
            self.status.config(text="Type a character name first", fg=RED)
            return
        self.lookup_id += 1
        lid = self.lookup_id
        self.status.config(text=f"Searching for {text}...", fg=DIM)

        def work():
            try:
                players = bd.find_players(text)
            except Exception as e:
                self.events.put((LOOKUP, "players_error", (lid, f"{type(e).__name__}: {e}")))
            else:
                self.events.put((LOOKUP, "players", (lid, players, then_start)))

        threading.Thread(target=work, daemon=True).start()

    def _on_lookup(self, kind, payload):
        if kind == "players_error":
            lid, message = payload
            if lid == self.lookup_id:
                self.status.config(text=f"Search failed: {message}", fg=RED)
            return
        lid, players, then_start = payload
        if lid != self.lookup_id:
            return  # an older search; a newer one is in flight
        text = self.name_var.get().strip().lower()
        self.matches = players[:20]
        self.listbox.delete(0, "end")
        for p in self.matches:
            self.listbox.insert("end", self._line(p))
        exact = [i for i, p in enumerate(self.matches) if p["username"].lower() == text]
        pick = exact[0] if len(exact) == 1 else (0 if len(self.matches) == 1 else None)
        if pick is not None:
            self.listbox.selection_clear(0, "end")
            self.listbox.selection_set(pick)
            self._select(self.matches[pick])
            if then_start and len(exact) == 1:
                self._start()
        elif self.matches:
            self.status.config(text="Several characters match - pick one from the list", fg=GOLD)
        else:
            self.status.config(text=f"No character found named {self.name_var.get().strip()!r}", fg=RED)

    # ----------------------------------------------------------------- actions
    def _open_folder(self):
        """Open the folder holding settings.json, effects.json, fx_report.txt and crash.log."""
        path = bd.app_data_dir()
        try:
            if hasattr(os, "startfile"):
                os.startfile(path)
            else:
                import subprocess
                subprocess.Popen(["xdg-open", path])
        except Exception:
            self.status.config(text=f"Data folder: {path}", fg=DIM)

    def _toggle_log(self):
        if self.log_var.get():
            self.log.grid(row=10, column=0, columnspan=3, sticky="we", padx=10, pady=(0, 10))
        else:
            self.log.grid_remove()

    def _set_running(self, running):
        self.running = running
        self.btn.config(text="Stop" if running else "Start", bg=RED if running else BLUE,
                        activebackground=RED if running else BLUE)
        state = "disabled" if running else "normal"
        for widget in (self.name_entry, self.find_btn, self.region_box, self.listbox):
            widget.config(state=state)
        self.hide_btn.config(state="normal" if running else "disabled")

    def toggle(self):
        if self.running:
            self.worker.stop()
            self.status.config(text="Stopping...", fg=DIM)
            return
        if self._region() is None:
            self.status.config(text="Region must be a whole number (1 or higher)", fg=RED)
            return
        if self.selected:
            self._start()
        elif self.name_var.get().strip():
            self.find(then_start=True)  # look the name up, then start if it is unambiguous
        else:
            self.status.config(text="Type a character name first", fg=RED)

    def _start(self):
        region = self._region()
        if region is None or not self.selected:
            return
        p = self.selected
        args = types.SimpleNamespace(region=region, name=p["username"], player=p["entity_id"],
                                     item=self.item_var.get().strip() or None,
                                     no_rivals=False, debug=False,
                                     player_hp=bool(self.hp_var.get()),
                                     fx=bool(self.fx_var.get()), fx_probe=bool(self.probe_var.get()),
                                     loot=bool(self.loot_var.get()))
        self.snap = None
        self.error_shown = False
        self._set_running(True)
        self.status.config(text=f"Starting {p['username']} in region {region}...", fg=DIM)
        self.worker.start(args)
        self._set_mode("overlay")

    def _log(self, text):
        self.log.config(state="normal")
        self.log.insert("end", text + "\n")
        if int(float(self.log.index("end"))) > 300:
            self.log.delete("1.0", "50.0")
        self.log.see("end")
        self.log.config(state="disabled")

    def close(self):
        if self.mode == "overlay":
            x, y = self.root.winfo_x(), self.root.winfo_y()
            if isinstance(x, int) and isinstance(y, int):
                self.overlay_pos = (x, y)
        self._set_lock(False)
        self.cfg.update(name=self.name_var.get().strip(), item=self.item_var.get().strip(),
                        selected=self.selected, show_log=bool(self.log_var.get()),
                        scale=self.scale, opacity=self.alpha, rows=self._rows_limit(),
                        player_hp=bool(self.hp_var.get()), fx=bool(self.fx_var.get()),
                        fx_sound=bool(self.snd_var.get()), fx_big=bool(self.big_var.get()),
                        loot=bool(self.loot_var.get()),
                        overlay_x=self.overlay_pos[0], overlay_y=self.overlay_pos[1])
        region = self._region()
        if region is not None:
            self.cfg["region"] = region
        save_config(self.cfg)
        self.worker.stop()
        self.root.destroy()

    # ------------------------------------------------------------------ events
    def _poll(self):
        try:
            try:
                self._poll_once()
            except Exception as e:  # one bad update must never stop the window from updating
                self._ui_error("update", e)
            try:
                self._watch_lock()  # independent of the update, so it always gets a chance to run
            except Exception as e:
                self._ui_error("unlock", e)
        finally:
            self.root.after(150, self._poll)

    def _ui_error(self, where, e):
        key = (where, type(e).__name__, str(e)[:80])
        if key == self._last_ui_error:
            return  # don't repeat the same problem every 150 ms
        self._last_ui_error = key
        import traceback
        try:
            self._log(f"[ui error] {where}: {type(e).__name__}: {e}")
        except Exception:
            pass
        try:  # a windowed exe has no console, so keep a record
            with open(os.path.join(bd.app_data_dir(), "crash.log"), "a") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n" + traceback.format_exc() + "\n")
        except OSError:
            pass

    def _poll_once(self):
        latest = None
        try:
            while True:
                gen, kind, payload = self.events.get_nowait()
                if gen == LOOKUP:
                    self._on_lookup(kind, payload)
                    continue
                if gen != self.worker.gen:
                    continue  # from a tracker we already stopped or replaced
                if kind == "snapshot":
                    latest = payload
                elif kind == "log":
                    self._log(payload)
                    if payload.startswith("[note]"):  # surface notes (e.g. health coverage) on screen
                        self.status.config(text=payload[7:107],
                                           fg=GOLD if "No data" in payload or "rejected" in payload else DIM)
                    elif payload.startswith("[fx] no live"):
                        self.status.config(text="enemy alerts off: no buff/combat table found (Setup > Open data folder)", fg=GOLD)
                elif kind == "status":
                    self.status.config(text=payload, fg=DIM)
                elif kind == "error":
                    self.error_shown = True
                    self.status.config(text=payload, fg=RED)
                    self._log("[error] " + payload)
                elif kind == "stopped":
                    self._set_running(False)
                    self._set_mode("setup")  # so errors and the Start button are visible
                    if not self.error_shown:
                        self.status.config(text="Stopped", fg=DIM)
        except queue.Empty:
            pass
        if latest is not None:
            self.render(latest)

    # --------------------------------------------------------------- rendering
    def _redraw(self):
        if self.snap is not None:
            self.render(self.snap)

    @staticmethod
    def _width(canvas):
        try:
            w = int(canvas.winfo_width())
        except (TypeError, ValueError):
            w = 0
        return w if w > 50 else 300

    def render(self, snap):
        self.snap = snap
        fight, fin = snap.get("fight"), snap.get("finished")
        was_live, self._was_live = self._was_live, bool(fight)   # a new fight starts with a fresh size
        if fight:
            data = fight
            self.monster.config(text=fight["enemy"])
            sub = f"Monster tier {fight['tier']}" if fight["tier"] is not None else ""
            if not fight["identified"]:
                sub = "identifying monster..."
            self.sub.config(text=sub)
            title = f"Live ranking  ({fight['players']} players)"
            rows = visible_rows(fight["board"], self._rows_limit())
        elif fin:
            data = fin
            self.monster.config(text=f"Last fight: {fin['enemy']}")
            self.sub.config(text=f"Final - you finished rank {fin['my_rank']} of {fin['players']}")
            title = "Final ranking"
            rows = visible_rows(fin["board"], MAX_FINAL_ROWS)   # the full list
        else:
            self.monster.config(text="Waiting for a fight...")
            self.sub.config(text="")
            self.you.config(text="-")
            self.need.config(text="")
            self.hp_label.config(text="")
            self._draw_bar(None)
            self._draw_hp(None)
            self._write_board("Ranking", [])
            self._tick_fx_once()
            self._update_loot()
            return

        value, top = data["value"], data["top"]
        self.you.config(text=f"{value:g}", fg=GREEN if top and value >= top else FG)
        if top:
            tiers = f"tiers {data['reached']}/{len(data['fixed'])}"
            if value >= top:
                self.need.config(text=f"TOP TIER REACHED (@{top:g})\n{tiers}", fg=GREEN)
            else:
                self.need.config(text=f"{top - value:g} more for top tier @{top:g}\n{tiers}", fg=GOLD)
        elif fight and fight["weighted"]:
            self.need.config(text="weighted loot:\nmore contribution = more loot", fg=DIM)
        else:
            self.need.config(text="", fg=DIM)
        self._draw_bar(data)
        self._draw_hp(fight)
        self._write_board(title, rows, grow_only=bool(fight) and was_live)
        self._tick_fx_once()
        self._update_loot()

    def _draw_bar(self, d):
        c = self.bar
        c.delete("all")
        w, s = self._width(c), self.scale
        if not d or not d.get("top"):
            c.create_text(w / 2, 18 * s, fill=DIM, text="no fixed contribution tiers" if d else "")
            return
        top, value = d["top"], d["value"]
        x0, x1, y0, y1 = 8, w - 8, round(18 * s), round(33 * s)
        small = max(6, round(7 * s))
        c.create_rectangle(x0, y0, x1, y1, fill=TRACK, outline="")
        frac = max(0.0, min(value / top, 1.0))
        c.create_rectangle(x0, y0, x0 + (x1 - x0) * frac, y1, outline="",
                           fill=GREEN if value >= top else BLUE)
        for m in d["fixed"]:
            if m <= 0:
                continue
            x = x0 + (x1 - x0) * min(m / top, 1.0)
            hit = value >= m
            c.create_line(x, y0 - 3, x, y1, fill=FG if hit else DIM)
            c.create_text(x, y0 - 4, text=f"{m:g}", fill=FG if hit else DIM,
                          font=("Segoe UI", small), anchor="se" if x > x1 - 14 else "s")

    def _draw_hp(self, fight):
        c = self.hp_bar
        c.delete("all")
        if not fight or fight.get("hp") is None:
            self.hp_label.config(text="Enemy HP: n/a" if fight else "")
            return
        hp, mx = fight["hp"], fight["max_hp"]
        if mx:
            self.hp_label.config(text=f"Enemy HP {hp:g} / {mx:g}   ({mx - hp:g} dealt by all)")
            w, h = self._width(c), round(10 * self.scale)
            c.create_rectangle(8, 1, w - 8, h - 1, fill=TRACK, outline="")
            c.create_rectangle(8, 1, 8 + (w - 16) * max(0.0, min(hp / mx, 1.0)), h - 1,
                               fill=RED, outline="")
        else:
            self.hp_label.config(text=f"Enemy HP {hp:g}")

    def _write_board(self, title, rows, grow_only=False):
        self.board_title.config(text=title)
        show_hp = bool(self.hp_var.get())
        self.legend.config(text="HP  green >50%  amber <50%  red <=10%  purple = dead"
                           if show_hp else "")
        t = self.board
        lines = 1 + len(rows)
        self._board_h = max(self._board_h, lines) if grow_only else lines   # no jumping mid-fight
        t.config(state="normal", height=self._board_h)
        t.delete("1.0", "end")

        def put(text, tag=None):
            if tag:
                t.insert("end", text, tag)
            else:
                t.insert("end", text)

        head = f"{'#':>3}  {'Player':<15} " + (f"{'Health':<11} " if show_hp else "") + f"{'Contrib':>9}\n"
        put(head, "head")
        me_line = None
        for i, r in enumerate(rows, start=2):
            if r is None:
                put(f"{'':>3}  {'...':<15}\n", "head")
                continue
            me = r["me"]
            put(f"{r['rank']:>3}  ", "me" if me else None)
            put(f"{r['name'][:15]:<15} ", "me" if me else ("dead_name" if r.get("dead") else None))
            if show_hp:
                for text, tag in hp_cell(r):
                    put(text, tag)
                put(" ", "me" if me else None)
            put(f"{r['value']:>9g}\n", "me" if me else None)
            if me:
                me_line = i
        t.config(state="disabled")
        if me_line:
            t.see(f"{me_line}.0")

    # ------------------------------------------------------- enemy effect alerts
    def _tick_fx(self):
        try:
            self._tick_fx_once()
            self._update_loot()
        except Exception as e:
            self._ui_error("alerts", e)
        finally:
            self.root.after(200, self._tick_fx)

    def _beep(self):
        if not self.snd_var.get():
            return
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONHAND)
        except Exception:
            try:
                self.root.bell()
            except Exception:
                pass

    def _set_loot_area(self, on):
        if on == self._loot_area:
            return
        self._loot_area = on
        if on:
            self.loot_title.pack(fill="x", padx=8, pady=(6, 1), before=self.status)
            self.loot_box.pack(fill="x", padx=8, before=self.status)
        else:
            self.loot_title.pack_forget()
            self.loot_box.pack_forget()

    def _update_loot(self, now=None):
        """The loot you received, under the final ranking. Fixed size (title + 4 lines), shown only
        once a fight has ended and hidden again when the next one starts."""
        now = time.time() if now is None else now
        snap = self.snap or {}
        show = bool(self.loot_var.get() and snap.get("finished") and not snap.get("fight"))
        self._set_loot_area(show)
        if not show:
            return
        loot, title, dim = snap.get("loot"), "Loot received", False
        if not snap.get("loot_available"):
            lines, dim = ["Loot unavailable: no inventory", "table found. See fx_report.txt", "(Setup > Open data folder)"], True
        elif loot is None:
            lines, dim = ["No loot data for this fight."], True
        else:
            items, waiting = loot["items"], (not loot["done"]) and now < loot["until"]
            if waiting:
                title = f"Loot received   (watching {max(1, int(loot['until'] - now) + 1)}s)"
            if loot.get("note"):
                lines, dim = [loot["note"]], True
            elif items:
                shown = items if len(items) <= 4 else items[:3]
                lines = [f"{q}x {n}" for n, q in shown]
                if len(items) > 4:
                    lines.append(f"+{len(items) - 3} more kinds of item")
            else:
                lines, dim = (["Waiting for loot..."] if waiting else ["No new items detected"]), True
        self.loot_title.config(text=title)
        t = self.loot_box
        t.config(state="normal")
        t.delete("1.0", "end")
        for ln in lines:
            t.insert("end", ln + "\n", "dim") if dim else t.insert("end", ln + "\n")
        t.config(state="disabled")

    def _set_fx_area(self, on):
        """Show or hide the whole alert strip (when 'Enemy alerts' is switched off)."""
        if on == self._fx_area:
            return
        self._fx_area = on
        if on:
            self.fx_slot.pack(fill="x", padx=8, pady=(4, 0), before=self.board_title)
        else:
            self.fx_slot.pack_forget()

    def _set_cover(self, state, bg=None, big="", small=""):
        """Show the green/red banner over the whole HUD (state 'attack'/'run'), or hide it (None)."""
        if state is None:
            if self._cover is not None:
                self.cover.place_forget()
                self._cover = None
            return
        for w in (self.cover, self.cover_big, self.cover_small):
            w.config(bg=bg)
        self.cover_big.config(text=big)
        self.cover_small.config(text=small)
        if self._cover is None:
            self.cover.place(x=0, y=0, relwidth=1, relheight=1)
            self.cover.lift()
        self._cover = state

    @staticmethod
    def _buff_line(b, now):
        bits = [b["name"]]
        if b.get("text"):
            bits.append(b["text"])
        else:
            if b.get("armor") is not None:
                bits.append(f"Armor {b['armor']:+g}%")
            if b.get("strength") is not None:
                bits.append(f"Str {b['strength']:+g}%")
        if b.get("expires_at") is not None:
            bits.append(f"{max(0, b['expires_at'] - now):.0f}s")
        return "  ".join(bits)

    @staticmethod
    def _tbl(table, rows):
        return "NOT FOUND" if not table else f"OK ({rows} rows)"

    def _alpha_boost(self, active):
        """Fully opaque while an alert is up, so it is easy to see through the overlay's transparency."""
        if active == self._boost:
            return
        self._boost = active
        if self.mode == "overlay":
            self.root.attributes("-alpha", 1.0 if active else self.alpha / 100)

    def _big_alert(self, title, sub, bg):
        """A large flashing banner in the middle of the screen; clicks go through it and it never
        takes focus from the game."""
        if not self.big_var.get():
            self._hide_big()
            return
        if self.big is None:
            self.big = tk.Toplevel(self.root)
            self.big.overrideredirect(True)
            self.big_title = tk.Label(self.big, text="", font=("Segoe UI", 60, "bold"), fg="#ffffff",
                                      padx=60, pady=4)
            self.big_sub = tk.Label(self.big, text="", font=("Segoe UI", 18, "bold"), fg="#ffffff",
                                    pady=6)
            self.big_title.pack()
            self.big_sub.pack(fill="x")
            self.big.withdraw()
        for w in (self.big, self.big_title, self.big_sub):
            w.config(bg=bg)
        self.big_title.config(text=title)
        self.big_sub.config(text=sub if len(sub) <= 36 else sub[:33] + "...")
        if not self._big_shown:
            self.big.update_idletasks()
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            w = self.big.winfo_reqwidth()
            if not (isinstance(sw, int) and isinstance(sh, int)):
                sw, sh = 1920, 1080
            if not isinstance(w, int):
                w = 520
            self.big.geometry("+%d+%d" % (max(0, (sw - w) // 2), int(sh * 0.10)))
            self.big.deiconify()
            self.big.attributes("-topmost", True)
            set_click_through(self.big, True, no_activate=True, alpha=1.0)
            self._big_shown = True

    def _hide_big(self):
        if self.big is not None and self._big_shown:
            self.big.withdraw()
            self._big_shown = False

    def _tick_fx_once(self, now=None):
        """The enemy's tracked buffs with seconds left, plus the banners: a green ATTACK! (the boss is
        exposed) or a flashing red RUN!, covering the whole HUD. RUN! wins when both are active."""
        now = time.time() if now is None else now
        fight = (self.snap or {}).get("fight")
        enabled = bool(self.fx_var.get())
        self._set_fx_area(enabled)
        fx = fight.get("fx") if (fight and enabled) else None
        run = fx.get("run") if fx else None
        att = fx.get("armor") if fx else None
        run_on = bool(run and (run["expires_at"] is None or run["expires_at"] > now))
        att_on = bool(att and (att["expires_at"] is None or att["expires_at"] > now))
        shown = self.mode == "overlay"
        flash = FLASH_RED if int(now * 3) % 2 == 0 else DARK_RED          # about 1.5 flashes a second
        if run_on:
            if run["event"] != self._last_run_event:
                self._last_run_event = run["event"]
                self._beep()
            left = "" if run["expires_at"] is None else f"   {max(0, run['expires_at'] - now):.0f}s"
            self._set_cover("run", flash, "RUN!", f"{run['name']}{left}") if shown else self._set_cover(None)
        elif att_on:
            left = "" if att["expires_at"] is None else f"   {max(0, att['expires_at'] - now):.0f}s"
            what = att.get("text") or (f"Armor {att['pct']:+g}%" if att.get("pct") is not None else "")
            small = f"{what}\n{' + '.join(att['names'])}{left}".strip()
            self._set_cover("attack", ATTACK_GREEN, "ATTACK!", small) if shown else self._set_cover(None)
        else:
            self._set_cover(None)

        texts, colours, status = ["", ""], [FG, FG], ""
        if fight and enabled and fx is None:
            texts[0], colours[0] = "Enemy alerts unavailable", DIM
            status = "see Setup > Open data folder"
        elif fight and enabled:
            buffs = sorted((b for b in fx.get("buffs", [])
                            if b["expires_at"] is None or b["expires_at"] > now),
                           key=lambda b: (b["expires_at"] is None, b["expires_at"] or 0))
            if not buffs:
                texts[0], colours[0] = "No tracked buffs active", DIM
            for i, b in enumerate(buffs[:2]):
                texts[i] = self._buff_line(b, now)
                colours[i] = GREEN if b.get("alert") == "attack" else RED if b.get("alert") == "run" else FG
            if len(buffs) > 2:
                texts[1] += f"   +{len(buffs) - 2} more"
            st = fx.get("status") or {}
            status = (f"buffs: {self._tbl(st.get('buffs'), st.get('buff_rows', 0))}   "
                      f"actions: {self._tbl(st.get('actions'), st.get('action_rows', 0))}")
        for w, t, c in zip(self.fx_lines, texts, colours):
            w.config(text=t, fg=c)
        self.fx_status.config(text=status)
        self._alpha_boost((run_on or att_on) and shown)
        if run_on:
            self._big_alert("RUN!", run["name"], flash)
        else:
            self._hide_big()

    def run(self):
        self.root.mainloop()


def main():
    try:
        App().run()
    except Exception:
        import traceback
        try:  # a windowed .exe has no console, so keep a record of what went wrong
            with open(os.path.join(bd.app_data_dir(), "crash.log"), "a") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n" + traceback.format_exc() + "\n")
        except OSError:
            pass
        raise


if __name__ == "__main__":
    main()
