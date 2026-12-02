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
         Lock   - click-through: mouse clicks pass to the game (Windows only).
                  To unlock, hold the mouse over the overlay's header for ~1 second.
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


def set_click_through(root, enabled):
    """Make the window ignore the mouse (Windows only). True if it was applied."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT = -20, 0x00080000, 0x00000020
        inner = root.winfo_id()
        for hwnd in {user32.GetParent(inner) or inner, inner}:
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            style = (style | WS_EX_LAYERED | WS_EX_TRANSPARENT) if enabled \
                else (style & ~WS_EX_TRANSPARENT)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        return True
    except Exception:
        return False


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
        self._build()
        self._apply_scale()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<ButtonPress-1>", self._drag_start)
        self.root.bind("<B1-Motion>", self._drag_move)
        self.root.bind("<Button-3>", lambda e: self._set_mode("setup") if self.mode == "overlay" else None)
        self.root.after(150, self._poll)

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
        for text, cmd, attr in (("X", self.close, "x_btn"), ("A+", lambda: self._bump_scale(0.1), "up_btn"),
                                ("A-", lambda: self._bump_scale(-0.1), "down_btn"),
                                ("Lock", self._toggle_lock, "lock_btn"),
                                ("Setup", lambda: self._set_mode("setup"), "setup_btn")):
            b = tk.Button(self.header, text=text, command=cmd, bg=PANEL, fg=FG, relief="flat",
                          activebackground=BG, activeforeground=FG, padx=4, pady=0, bd=0)
            self._fonted.append((b, 8, "normal", "Segoe UI"))
            b.pack(side="right", padx=1)
            setattr(self, attr, b)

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
        self.log = tk.Text(top, height=6, width=40, font=("Consolas", 9), bg=PANEL, fg=DIM,
                           borderwidth=0, highlightthickness=0, wrap="word", state="disabled")

        # --- the HUD itself ------------------------------------------------------
        self.body = tk.Frame(r, bg=BG)
        b = self.body
        self.monster = self._label(b, size=13, weight="bold", text="Waiting for a fight...", anchor="w")
        self.monster.pack(fill="x", padx=8, pady=(6, 0))
        self.sub = self._label(b, size=9, text="", fg=DIM, anchor="w")
        self.sub.pack(fill="x", padx=8)

        row = tk.Frame(b, bg=BG)
        row.pack(fill="x", padx=8)
        self._label(row, size=9, text="YOU", fg=DIM).pack(side="left", anchor="s", pady=2)
        self.you = self._label(row, size=24, weight="bold", text="-")
        self.you.pack(side="left", padx=8)
        self.need = self._label(row, size=9, text="", anchor="w", justify="left")
        self.need.pack(side="left", fill="x", expand=True)

        self.bar = tk.Canvas(b, width=10, height=40, bg=PANEL, highlightthickness=0)
        self.bar.pack(fill="x", padx=8)
        self.bar.bind("<Configure>", lambda e: self._redraw())

        self.hp_label = self._label(b, size=9, text="", fg=DIM, anchor="w")
        self.hp_label.pack(fill="x", padx=8, pady=(4, 0))
        self.hp_bar = tk.Canvas(b, width=10, height=10, bg=PANEL, highlightthickness=0)
        self.hp_bar.pack(fill="x", padx=8)
        self.hp_bar.bind("<Configure>", lambda e: self._redraw())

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
        self.legend = self._label(b, size=7, text="", fg=DIM, anchor="w")
        self.legend.pack(fill="x", padx=8)

        self.status = self._label(b, size=8, text="Pick a character and press Start", fg=DIM, anchor="w")
        self.status.pack(fill="x", padx=8, pady=(4, 6))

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
        self.board.tag_configure("me", font=("Consolas", mono, "bold"))
        self.bar.config(height=round(40 * s))
        self.hp_bar.config(height=round(10 * s))
        self._redraw()

    def _bump_scale(self, delta):
        self.scale = round(min(1.8, max(0.7, self.scale + delta)), 2)
        self._apply_scale()

    def _on_alpha(self, value):
        try:
            self.alpha = min(100, max(30, int(float(value))))
        except (TypeError, ValueError):
            return
        if self.mode == "overlay":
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
        if mode == "overlay":
            self.settings.pack_forget()
            self.header.pack(side="top", fill="x", before=self.body)
            r.overrideredirect(True)
            r.attributes("-topmost", True)
            r.attributes("-alpha", self.alpha / 100)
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
            self.settings.pack(side="top", fill="x", before=self.body)
            r.overrideredirect(False)
            r.attributes("-topmost", False)
            r.attributes("-alpha", 1.0)
            r.geometry("")
        r.update_idletasks()
        r.deiconify()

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

    def _set_lock(self, on):
        if on == self.locked:
            return
        if on and not set_click_through(self.root, True):
            self.status.config(text="Click-through isn't available here (Windows only)", fg=RED)
            return
        if not on and self.locked:
            set_click_through(self.root, False)
        self.locked = on
        self.hover_since = None
        self.lock_btn.config(text="Unlock" if on else "Lock")
        self.title_lbl.config(text="LOCKED - rest the mouse here to unlock" if on else TITLE,
                              fg=GOLD if on else DIM)

    def _watch_unlock(self):
        """While click-through is on, resting the pointer on the header unlocks it."""
        if not self.locked:
            return
        try:
            px, py = self.root.winfo_pointerxy()
            x0, y0 = self.header.winfo_rootx(), self.header.winfo_rooty()
            x1, y1 = x0 + self.header.winfo_width(), y0 + self.header.winfo_height()
            inside = x0 <= px <= x1 and y0 <= py <= y1
        except (TypeError, ValueError):
            return
        if not inside:
            self.hover_since = None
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
    def _toggle_log(self):
        if self.log_var.get():
            self.log.grid(row=7, column=0, columnspan=3, sticky="we", padx=10, pady=(0, 10))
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
                                     player_hp=bool(self.hp_var.get()))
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
                        player_hp=bool(self.hp_var.get()),
                        overlay_x=self.overlay_pos[0], overlay_y=self.overlay_pos[1])
        region = self._region()
        if region is not None:
            self.cfg["region"] = region
        save_config(self.cfg)
        self.worker.stop()
        self.root.destroy()

    # ------------------------------------------------------------------ events
    def _poll(self):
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
        self._watch_unlock()
        self.root.after(150, self._poll)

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
        self._write_board(title, rows)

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

    def _write_board(self, title, rows):
        self.board_title.config(text=title)
        show_hp = bool(self.hp_var.get())
        self.legend.config(text="HP  green >50%   amber <50%   red <=10%   purple = dead   (max HP estimated)"
                           if show_hp else "")
        t = self.board
        t.config(state="normal", height=1 + len(rows))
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
