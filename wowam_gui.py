#!/usr/bin/env python3
"""Tkinter front-end for wowam. Run: python wowam_gui.py  (or: python wowam.py gui)"""
from __future__ import annotations

import base64
import os
import queue
import random
import sys
import threading
import time
import webbrowser
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter import font as tkfont
except ImportError:  # e.g. Fedora/Bazzite without python3-tkinter
    tk = None

import wowam
import wowam_art

ICON = 28  # addon icon size in the lists
# Colors are plain data so the themes stay easy to tweak. Text/background pairs are all >= 4.5:1 contrast.
# "warcraft" borrows the game's own: gold NORMAL_FONT_COLOR text, red errors, uncommon-green for updates,
# poor-quality grey for pinned addons, quest-log parchment for the log.
PALETTES = {
    "warcraft": dict(bg="#1b1611", fg="#ffd100", field="#0b0907", btn="#5c0c0c", btn_active="#8c1a14",
                     border="#6b6257", sel="#4a3608", sel_fg="#ffffff", accent="#ffd100", muted="#a8a090",
                     error="#ff4040", update="#1eff00", pinned="#9d9d9d", text="#f2e8d0",
                     log_bg="#d4ad72", log_fg="#2a1906", link="#7a1500"),
    "light": dict(bg="#f3f3f3", fg="#1f1f1f", field="#ffffff", btn="#e4e4e4", btn_active="#d4d4d4",
                  border="#c4c4c4", sel="#cfe3f7", sel_fg="#000000", accent="#1a6fd1", muted="#5f5f5f",
                  error="#b00020", update="#9a5b00", pinned="#707070"),
    "dark": dict(bg="#1e1f22", fg="#e6e6e6", field="#2b2d31", btn="#3a3c41", btn_active="#4b4e55",
                 border="#4b4e55", sel="#2d4f7c", sel_fg="#ffffff", accent="#5b9cf5", muted="#9a9da3",
                 error="#ff7b7b", update="#e5a63a", pinned="#8f9298"),
}


NAMED_FONTS = ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont", "TkCaptionFont", "TkTooltipFont")


def upgrade_look(cfg: dict) -> bool:
    """Once per config: move a saved theme of "auto" to the Warcraft look. Before 1.5, "auto" was the default
    and Settings saved it with everything else, so it rarely means anyone chose it. A later choice of "auto"
    sticks (look_upgraded marks the config as done). Returns True when it switched."""
    if cfg.get("look_upgraded"):
        return False
    switch = str(cfg.get("theme") or "").lower() == "auto"
    cfg["look_upgraded"] = True
    if switch:
        cfg["theme"] = "warcraft"
    wowam.update_config_file(look_upgraded=True, **({"theme": "warcraft"} if switch else {}))
    return switch


def wow_font_family(root, addons_dir=None) -> str:
    """WoW's UI font, Friz Quadrata: installed on the system, or a FRIZQT__.TTF found in a WoW folder, an addon
    or picked in Settings (loaded for this process only). Else the closest classic serif this system has."""
    font_file = wowam_art.find_wow_font(addons_dir)
    if font_file:
        family = wowam_art.register_font(font_file)
        if family and family.lower() in {f.lower() for f in tkfont.families(root)}:
            return family
    have = {f.lower(): f for f in tkfont.families(root)}
    for want in ("Friz Quadrata TT", "Friz Quadrata Std", "Friz Quadrata", "Georgia", "Palatino Linotype",
                 "Book Antiqua", "DejaVu Serif", "Noto Serif", "Liberation Serif", "Times New Roman"):
        if want.lower() in have:
            return have[want.lower()]
    return tkfont.nametofont("TkDefaultFont").cget("family")


def index_file_name(mod: dict | None, file_id) -> str | None:
    """The zip name CurseForge gives a file, from the mod's latestFilesIndexes (no extra request)."""
    for i in (mod or {}).get("latestFilesIndexes") or []:
        if i.get("fileId") == file_id:
            return i.get("filename")
    return None


def image_scale(nat_w: int, nat_h: int, size, avail: int) -> tuple:
    """How to show a description's picture: (zoom, subsample) for Tk's PhotoImage, which scales by whole
    numbers only, so zoom/subsample is the closest fraction to the size the page asked for (`size`: width and
    height, each pixels, "N%" of the text width, or None). Never wider than the text (`avail`), never enlarged."""
    w, h = size or (None, None)
    if isinstance(w, str):
        w = avail * float(w.rstrip("%")) / 100
    ratio = w / nat_w if w else (h / nat_h if isinstance(h, int) else 1.0)
    ratio = min(ratio, avail / nat_w, 1.0)
    if ratio >= 0.97:
        return 1, 1
    best = (1, max(1, -(-1 // ratio)))  # whole-number shrink: always fits
    for zoom in (2, 3, 4):
        if nat_w * nat_h * zoom * zoom > 12_000_000:  # the zoomed copy lives in memory for a moment
            break
        sub = -(-zoom // ratio)  # round up, so it is never larger than asked
        if abs(zoom / sub - ratio) < abs(best[0] / best[1] - ratio) - 1e-9:
            best = (zoom, sub)
    return int(best[0]), int(best[1])


TOOL_ICON = 20  # px, toolbar icons


class Tooltip:
    """A small label under a widget after the mouse rests on it (Tk has none of its own)."""
    DELAY = 350

    def __init__(self, app, widget, text):
        self.app, self.widget, self.text = app, widget, text
        self.win = self.job = None
        widget.bind("<Enter>", self._enter, add="+")
        widget.bind("<Leave>", self._leave, add="+")
        widget.bind("<Motion>", self._enter, add="+")  # (re)arm if an Enter was swallowed
        for ev in ("<ButtonPress>", "<Destroy>"):
            widget.bind(ev, self._hide, add="+")

    def _inside(self) -> bool:
        try:
            x, y = self.widget.winfo_pointerxy()
            return (self.widget.winfo_rootx() <= x < self.widget.winfo_rootx() + self.widget.winfo_width()
                    and self.widget.winfo_rooty() <= y < self.widget.winfo_rooty() + self.widget.winfo_height())
        except tk.TclError:
            return False

    def _enter(self, _e=None):
        if self.win or self.job:
            return
        self.job = self.widget.after(self.DELAY, self._show)

    def _leave(self, _e=None):
        # Windows can send a Leave when a window opens near the pointer; only hide once it really left
        if not self._inside():
            self._hide()

    def _show(self):
        self.job = None
        try:
            if not self.widget.winfo_exists():
                return
            p = self.app.pal
            self.win = tk.Toplevel(self.widget)
            self.win.wm_overrideredirect(True)
            self.win.wm_attributes("-topmost", True)
            self.win.configure(background=p["border"])
            tk.Label(self.win, text=self.text(), background=p["field"], foreground=p["fg"], padx=6, pady=2,
                     font=self.app.fonts["tip"]).pack(padx=1, pady=1)
            self.win.update_idletasks()
            x = min(self.widget.winfo_rootx(), self.widget.winfo_screenwidth() - self.win.winfo_reqwidth() - 4)
            self.win.wm_geometry(f"+{max(0, x)}+{self.widget.winfo_rooty() + self.widget.winfo_height() + 4}")
        except tk.TclError:
            self.win = None

    def _hide(self, _e=None):
        if self.job:
            try:
                self.widget.after_cancel(self.job)
            except tk.TclError:
                pass
            self.job = None
        if self.win:
            try:
                self.win.destroy()
            except tk.TclError:
                pass
            self.win = None

    def restyle(self):
        self._hide()


def set_dark_titlebar(win, dark: bool) -> None:
    """Windows 10/11: make the native title bar match the theme. Silently does nothing elsewhere."""
    if os.name != "nt":
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (19 on early Windows 10 builds)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                break
    except Exception:
        pass


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = wowam.load_config()
        upgrade_look(self.cfg)
        self.theme_name = None
        self.pal = PALETTES["light"]
        self.mgr: wowam.Manager | None = None
        self.pending: dict[str, dict] = {}
        self.busy = False
        self.q: queue.Queue = queue.Queue()
        self.next_check = 0.0
        self.details: list = []             # open DetailsWindows (restyled and refreshed with the list)
        self.dl_watch: wowam.DownloadWatch | None = None  # hand downloads we're waiting for (Downloads folder)
        self.dl_queue: list = []            # finished zips waiting for the worker to be free
        self._dl_polling = False

        root.title(f"WoW Addon Manager {wowam.__version__}")
        try:  # our own icon (drawn in wowam_art, so it needs no file next to the script) instead of Tk's feather
            self.app_icon = tk.PhotoImage(master=root, data=wowam_art.app_icon(64).tk_data())
            root.iconphoto(True, self.app_icon)  # True: dialogs get it too
        except (tk.TclError, wowam_art.ImageError):
            pass
        root.geometry("1200x620")
        root.minsize(760, 420)

        self.update_info: dict | None = None
        self.next_app_check = 0.0
        self.kit: dict | None = None        # Warcraft theme images (wowam_art.build_kit), once the art is on disk
        self.art_imgs: dict = {}            # their tk.PhotoImages (Tk forgets an image nobody references)
        self.wow_theme_ready = False
        self.icons = wowam_art.IconStore()
        self.icon_photos: dict = {}         # icon key -> PhotoImage
        self.icon_busy: set = set()         # keys a worker is looking up
        self.icon_trees: list = []          # trees whose rows (iid = icon key) show icons
        self.blank_icon = tk.PhotoImage(width=ICON, height=ICON)  # keeps names aligned while icons load
        self.fonts = {"title": tkfont.Font(root, size=13, weight="bold"),
                      "button": tkfont.Font(root, size=9, weight="bold"),
                      "log": tkfont.Font(root, size=10), "tip": tkfont.Font(root, size=9)}
        self.plain_fonts = {n: tkfont.nametofont(n).cget("family") for n in NAMED_FONTS}
        self.wow_family = wow_font_family(root, self.cfg.get("addons_dir") or None)
        self.banner = ttk.Frame(root, style="Banner.TFrame", padding=(10, 6))  # shown only when wowam has an update
        self.bar = bar = ttk.Frame(root, padding=(8, 8, 8, 4))
        bar.pack(fill="x")
        self.buttons = []
        # Packed first so a narrow window clips the other buttons, never this one.
        self.menus: list = []               # every tk.Menu, restyled with the theme
        self.tips: list = []                # toolbar tooltips
        self.tool: dict = {}                # toolbar key -> button
        self.tool_text: dict = {}           # toolbar key -> what its tooltip says right now
        self.tool_icon: dict = {}           # toolbar key -> icon name right now
        self.tool_imgs: dict = {}           # (icon name, state) -> PhotoImage
        # Packed first so a narrow window clips the other buttons, never this one.
        self._tool_button("settings", "Settings", self.open_settings, side="right")
        groups = [[("check", "Check for Updates", self.check), ("update_all", "Update All", self.update_all),
                   ("update", "Update Selected", self.update_selected)],
                  [("browse", "Browse / Install…", self.open_install),
                   ("install_file", "Install from File…", self.install_from_file),
                   ("manual", "Manual Downloads…", self.open_manual), ("scan", "Scan Folder", self.scan)],
                  [("details", "Details…", self.open_details_selected), ("toggle", "Disable", self.toggle_enabled),
                   ("pin", "Pin", self.toggle_pin), ("remove", "Remove…", self.remove)]]
        for n, grp in enumerate(groups):
            if n:
                ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=2)
            for key, text, cmd in grp:
                self._tool_button(key, text, cmd, side="left")
        # the right-click menu on the list: what acts on the selected rows, with labelled items
        self.addon_menu = self._menu(bar, [
            ("Update Selected", self.update_selected), ("Details…", self.open_details_selected), None,
            ("Disable", self.toggle_enabled), ("Pin", self.toggle_pin), None, ("Remove…", self.remove)],
            before=self._refresh_addon_menu)

        pane = ttk.PanedWindow(root, orient="vertical")
        pane.pack(fill="both", expand=True, padx=8)
        tree_frame = ttk.Frame(pane, style="Panel.TFrame")
        cols = ("version", "status", "channel")
        self.tree = ttk.Treeview(tree_frame, columns=cols, selectmode="extended")
        self.icon_trees.append(self.tree)
        self.tree.heading("#0", text="Addon")
        self.tree.heading("version", text="Installed version")
        self.tree.heading("status", text="Status")
        self.tree.heading("channel", text="Channel")
        self.tree.column("#0", width=260)
        self.tree.column("version", width=360)
        self.tree.column("status", width=150)
        self.tree.column("channel", width=90)
        sb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")  # first, so a wide list can't squeeze it out
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Button-3>", self._row_menu)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._sync_toolbar())
        self.tree.bind("<Double-1>", lambda e: self.tree.identify_row(e.y) and self.open_details(self.tree.identify_row(e.y)))
        pane.add(tree_frame, weight=4)

        log_frame = ttk.Frame(pane, style="Panel.TFrame")
        self.logbox = LogView(log_frame)
        pane.add(log_frame, weight=1)
        self.panels = (tree_frame, log_frame)

        self.status = tk.StringVar(value="Ready")
        self.status_bar = ttk.Frame(root)
        self.status_bar.pack(fill="x")
        ttk.Label(self.status_bar, textvariable=self.status, anchor="w", padding=(8, 8)).pack(
            side="left", fill="x", expand=True)
        self.frog_count = ttk.Label(self.status_bar, compound="left", padding=(4, 0, 10, 0))  # shown once you catch one
        self.frog = Frog(self, self.status_bar)

        self.apply_theme()
        root.after(100, self._drain)
        root.after(1000, self._tick)
        self.load_art()
        if self._init_manager():
            self.refresh_list()
            self.check()
        else:
            self.status.set("Not set up yet.")
            root.after(300, self.setup)

    # ------------------------------------------------------------ toolbar
    def _tool_button(self, key, text, cmd, side):
        b = ttk.Button(self.bar, command=cmd, style="Tool.TButton", takefocus=False)
        b.pack(side=side, padx=(0, 3) if side == "left" else 0)
        self.tool[key] = b
        self.tool_text[key] = text
        self.tool_icon[key] = {"toggle": "disable", "pin": "pin"}.get(key, key)
        self.buttons.append(b)
        self.tips.append(Tooltip(self, b, lambda k=key: self.tool_text[k]))

    def _build_tool_icons(self):
        """Monochrome icons in the theme's text colors (normal, under the mouse, disabled)."""
        p = self.pal
        rgb = lambda h: tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))
        cols = {"normal": rgb(p["fg"]), "active": rgb("#ffffff" if self.theme_name == "warcraft" else p["accent"]),
                "disabled": rgb(p["muted"])}
        self.tool_imgs = {}
        for name in {n for n in wowam_art.ICON_SHAPES}:
            for state, c in cols.items():
                self.tool_imgs[(name, state)] = tk.PhotoImage(
                    master=self.root, data=wowam_art.toolbar_icon(name, c, TOOL_ICON).tk_data())
        self._sync_toolbar()

    def _sync_toolbar(self):
        """Pin/Unpin and Disable/Enable show what they'd do to the selected addons."""
        entries = [self.mgr.installed[i] for i in self.selected() if i in self.mgr.installed] if self.mgr else []
        off = bool(entries) and all(e.get("disabled") for e in entries)
        pinned = bool(entries) and all(e.get("pinned") for e in entries)
        self.tool_icon["toggle"], self.tool_text["toggle"] = ("enable", "Enable") if off else ("disable", "Disable")
        self.tool_icon["pin"], self.tool_text["pin"] = ("unpin", "Unpin") if pinned else ("pin", "Pin")
        for key, b in self.tool.items():
            name = self.tool_icon[key]
            if (name, "normal") in self.tool_imgs:
                b.configure(image=(self.tool_imgs[(name, "normal")], "disabled", self.tool_imgs[(name, "disabled")],
                                   "active", self.tool_imgs[(name, "active")]))

    # ------------------------------------------------------------ menus
    def _menu(self, parent, items, before=None):
        """A tk.Menu of (label, command) items (None = separator), styled by apply_theme.
        `before` runs each time it opens, to adjust labels and enabled states."""
        m = tk.Menu(parent, tearoff=0, postcommand=before)
        for it in items:
            m.add_separator() if it is None else m.add_command(label=it[0], command=it[1])
        self.menus.append(m)
        self._style_menu(m)
        return m

    def _style_menu(self, m):
        p = self.pal
        m.configure(background=p["field"], foreground=p["fg"], activebackground=p["sel"],
                    activeforeground=p["sel_fg"], disabledforeground=p["muted"], borderwidth=1, relief="solid")

    def _refresh_addon_menu(self):
        """Label the toggles for what they'd do to the selection, and grey out what needs one."""
        ids = self.selected()
        entries = [self.mgr.installed[i] for i in ids if i in self.mgr.installed] if self.mgr else []
        off = bool(entries) and all(e.get("disabled") for e in entries)
        pinned = bool(entries) and all(e.get("pinned") for e in entries)
        m = self.addon_menu
        m.entryconfigure(0, state="normal" if entries else "disabled")
        m.entryconfigure(1, state="normal" if len(entries) == 1 else "disabled")
        m.entryconfigure(3, label="Enable" if off else "Disable", state="normal" if entries else "disabled")
        m.entryconfigure(4, label="Unpin" if pinned else "Pin", state="normal" if entries else "disabled")
        m.entryconfigure(6, state="normal" if entries else "disabled")

    def _row_menu(self, event):
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
        if self.tree.selection() and not self.busy:
            self._refresh_addon_menu()
            self.addon_menu.tk_popup(event.x_root, event.y_root)

    # ------------------------------------------------------------ theme
    def resolve_theme(self) -> str:
        t = str(self.cfg.get("theme") or "warcraft").lower()
        if t == "auto":
            return "dark" if wowam.system_prefers_dark() else "light"
        return t if t in PALETTES else "warcraft"

    def style_window(self, win):
        """Give a dialog the current theme's background and title bar (call right after creating it)."""
        win.configure(background=self.pal["bg"])
        set_dark_titlebar(win, self.theme_name != "light")
        if not getattr(win, "_backdrop", None):
            # a frame under everything, so the gaps between widgets show the theme's texture, not a flat color
            win._backdrop = ttk.Frame(win)
            win._backdrop.place(x=0, y=0, relwidth=1, relheight=1)
            win._backdrop.lower()

    def apply_theme(self, force=False):
        """(Re)style every widget. Cheap no-op when the resolved theme hasn't changed."""
        name = self.resolve_theme()
        if name == self.theme_name and not force:
            return
        self.theme_name = name
        p = self.pal = PALETTES[name]
        wow = name == "warcraft"
        if wow and self.kit is None:
            self.load_art()  # until it arrives: the Warcraft colors on plain widgets
        s = ttk.Style()
        try:
            # clam is the only built-in theme whose colors we can fully control; wowam-warcraft is clam
            # with the game's textures as its buttons, checkboxes, scrollbars, fields and frames
            s.theme_use("wowam-warcraft" if wow and self._wow_theme() else "clam")
        except tk.TclError:
            pass
        s.configure(".", background=p["bg"], foreground=p["fg"], fieldbackground=p["field"],
                    troughcolor=p["field"], bordercolor=p["border"], lightcolor=p["bg"], darkcolor=p["bg"],
                    selectbackground=p["sel"], selectforeground=p["sel_fg"], insertcolor=p["fg"],
                    focuscolor=p["accent"])
        s.map(".", foreground=[("disabled", p["muted"])])
        s.configure("TButton", background=p["btn"], lightcolor=p["btn"], darkcolor=p["btn"], padding=(8, 3))
        s.map("TButton", background=[("disabled", p["bg"]), ("active", p["btn_active"])],
              bordercolor=[("focus", p["accent"])])
        for w in ("TEntry", "TCombobox"):
            s.configure(w, fieldbackground=p.get("entry_field", p["field"]), foreground=p["fg"], lightcolor=p["field"],
                        darkcolor=p["field"], arrowcolor=p["fg"])
        s.map("TEntry", fieldbackground=[("disabled", p["bg"])])
        s.map("TCombobox", fieldbackground=[("readonly", p["field"]), ("disabled", p["bg"])],
              foreground=[("readonly", p["fg"])], background=[("active", p["btn_active"])])
        s.configure("TCombobox", background=p["btn"])
        for w in ("TCheckbutton", "TRadiobutton"):
            # clam draws the tick/dot with indicatorforeground (black by default: invisible on dark)
            s.configure(w, indicatorbackground=p["field"], indicatorforeground=p["accent"],
                        upperbordercolor=p["border"], lowerbordercolor=p["border"])
            s.map(w, indicatorforeground=[("disabled", p["muted"])],
                  indicatorbackground=[("pressed", p["btn_active"]), ("disabled", p["bg"])],
                  background=[("active", p["bg"])])
        s.configure("TLabelframe", background=p["bg"], bordercolor=p["border"])
        s.configure("TLabelframe.Label", background=p["bg"], foreground=p["fg"])
        s.configure("Treeview", background=p["field"], fieldbackground=p["field"], foreground=p["fg"],
                    rowheight=ICON + 6)
        s.map("Treeview", background=[("selected", p["sel"])], foreground=[("selected", p["sel_fg"])])
        s.configure("Treeview.Heading", background=p["btn"], foreground=p["fg"], relief="flat",
                    lightcolor=p["btn"], darkcolor=p["btn"])
        s.map("Treeview.Heading", background=[("active", p["btn_active"])])
        s.configure("TScrollbar", background=p["btn"], arrowcolor=p["fg"], lightcolor=p["btn"],
                    darkcolor=p["btn"], troughcolor=p["field"])
        s.map("TScrollbar", background=[("active", p["btn_active"])])
        s.configure("Banner.TFrame", background=p["sel"])
        s.configure("Banner.TLabel", background=p["sel"], foreground=p["sel_fg"])
        s.configure("TPanedwindow", background=p["bg"])
        s.configure("Sash", background=p["border"])
        # classic tk widgets and the combobox drop-down list ignore ttk styles
        self.root.option_add("*TCombobox*Listbox.background", p["field"])
        self.root.option_add("*TCombobox*Listbox.foreground", p["fg"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", p["sel"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", p["sel_fg"])
        self._style_fonts(s, p, wow)
        self.logbox.style(p.get("log_bg", p["field"]), p.get("log_fg", p["fg"]),
                          self.fonts["log"] if wow else "TkFixedFont",
                          self.art_imgs.get("parchment") if wow and self.wow_theme_ready else None)
        self.tree.tag_configure("update", foreground=p["update"])
        self.tree.tag_configure("pinned", foreground=p["pinned"])
        self.tree.tag_configure("disabled", foreground=p["muted"])
        for m in self.menus:
            self._style_menu(m)
        s.configure("Tool.TButton", padding=(5, 4))
        self._build_tool_icons()
        for t in self.tips:
            t.restyle()
        art = wow and self.wow_theme_ready
        for f in self.panels:
            f.configure(padding=9 if art else 0)
        if self.icon_photos:  # the icon frame differs between the looks
            self.icon_photos.clear()
            self.refresh_list()
        self.frog.restyle()
        self.details = [d for d in self.details if d.win.winfo_exists()]
        for d in self.details:
            d.restyle()
        self.style_window(self.root)
        for w in self.root.winfo_children():
            if isinstance(w, tk.Toplevel):
                self.style_window(w)

    def _style_fonts(self, s, p, wow):
        # the game sets nearly all of its UI text in one face, so the Warcraft look does too
        for n in NAMED_FONTS:
            tkfont.nametofont(n).configure(family=self.wow_family if wow else self.plain_fonts[n])
        for f in self.fonts.values():
            f.configure(family=self.wow_family if wow else self.plain_fonts["TkDefaultFont"])
        btn = self.fonts["button"] if wow else "TkDefaultFont"
        s.configure("TButton", font=btn, padding=(2, 0) if wow and self.wow_theme_ready else (8, 3))
        s.configure("Treeview.Heading", font=btn)
        if wow:  # the game's button text: gold, white under the mouse, grey when disabled
            s.map("TButton", foreground=[("disabled", "#808080"), ("active", "#ffffff")])
            s.configure("Treeview.Heading", background="#2a2119", lightcolor="#2a2119", darkcolor="#2a2119",
                        bordercolor="#4a4238")
            s.map("Treeview.Heading", background=[("active", "#3a2e22")])
            s.configure("Treeview", bordercolor=p["field"], lightcolor=p["field"], darkcolor=p["field"])
        else:
            s.map("TButton", foreground=[("disabled", p["muted"])])

    def load_art(self):
        """Get the classic UI textures (downloaded on first use, then cached) and build the theme's images
        on a worker thread; the theme switches over when they're ready."""
        if getattr(self, "_art_loading", False) or self.kit is not None:
            return
        self._art_loading = True
        self.fonts["button"].configure(family=self.wow_family)
        button_h = self.fonts["button"].metrics("linespace") + 9

        def bg():
            kit = None
            try:
                if wowam_art.ensure_art(log=self.log):
                    art = wowam_art.load_art()
                    if art:
                        kit = wowam_art.build_kit(art, button_h=button_h, row_h=ICON + 6)
            except Exception as e:  # never let the look break the app
                self.log(f"! Couldn't build the Warcraft look: {e!r}")
            self.ui(lambda: self._art_ready(kit))
        threading.Thread(target=bg, daemon=True).start()

    def _art_ready(self, kit):
        self._art_loading = False
        if not kit:
            return
        self.kit = kit
        if self.theme_name == "warcraft":
            self.apply_theme(force=True)
        self.icon_photos.clear()  # rebuilt from the disk cache, now in the game's icon frame
        self.refresh_list()  # addons without an icon get the game's question-mark icon

    def _wow_theme(self) -> bool:
        """Create the wowam-warcraft ttk theme from the textures, once. False until they're loaded."""
        if self.wow_theme_ready:
            return True
        if not self.kit:
            return False
        im = self.art_imgs
        for k, v in self.kit.items():
            if isinstance(v, wowam_art.Image) and k != "question":
                im[k] = tk.PhotoImage(master=self.root, data=v.tk_data())
        s = ttk.Style()
        s.theme_create("wowam-warcraft", parent="clam")
        s.theme_use("wowam-warcraft")
        s.element_create("Wow.bg", "image", im["bg"], width=1, height=1, sticky="nsew")
        s.element_create("Wow.listbg", "image", im["list"], width=1, height=1, sticky="nsew")
        s.element_create("Wow.button", "image", im["button"], ("disabled", im["button_disabled"]),
                         ("pressed", im["button_pressed"]), ("active", im["button_active"]),
                         border=(10, 6, 10, 6), padding=(5, 2, 5, 2), sticky="nsew")
        # stone under the button: ttk first fills a widget with its background color, which would show
        # through the image's transparent rounded corners
        s.layout("TButton", [("Wow.bg", {"sticky": "nswe"}), ("Wow.button", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})]})])
        s.element_create("Wow.check", "image", im["check_off"], ("disabled", im["check_disabled"]),
                         ("pressed", im["check_pressed"]), ("selected", im["check_on"]), sticky="")
        s.element_create("Wow.radio", "image", im["radio_off"], ("selected", im["radio_on"]), sticky="")
        for style, el, part in (("TCheckbutton", "Wow.check", "Checkbutton"),
                                ("TRadiobutton", "Wow.radio", "Radiobutton")):
            s.layout(style, [(f"{part}.padding", {"sticky": "nswe", "children": [
                (el, {"side": "left", "sticky": ""}),
                (f"{part}.focus", {"side": "left", "sticky": "w", "children": [
                    (f"{part}.label", {"sticky": "nswe"})]})]})])
        # the scrollbar finds its parts by the last word of their names: thumb, uparrow, downarrow
        s.element_create("Wow.thumb", "image", im["thumb"], border=(0, 6, 0, 6), height=16, sticky="nsew")
        s.element_create("Wow.uparrow", "image", im["arrow_up"], sticky="")
        s.element_create("Wow.downarrow", "image", im["arrow_down"], sticky="")
        s.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Wow.uparrow", {"side": "top", "sticky": ""}), ("Wow.downarrow", {"side": "bottom", "sticky": ""}),
            ("Wow.thumb", {"sticky": "nswe"})]})])
        s.element_create("Wow.field", "image", im["entry"], border=(8, 6, 8, 6), padding=(7, 4, 7, 4),
                         sticky="nsew")
        s.layout("TEntry", [("Wow.field", {"sticky": "nswe", "children": [
            ("Entry.padding", {"sticky": "nswe", "children": [("Entry.textarea", {"sticky": "nswe"})]})]})])
        s.element_create("Wow.panel", "image", im["panel"], border=24, sticky="nsew")
        s.layout("Panel.TFrame", [("Wow.panel", {"sticky": "nswe"})])
        # textured backgrounds, as in the game: stone behind everything, darker stone behind lists. width/height
        # 1 keep the 256px tile from becoming every widget's minimum size; ttk tiles it from each widget's corner.
        s.layout("TFrame", [("Wow.bg", {"sticky": "nswe"})])
        for style in ("TPanedwindow", "Vertical.TPanedwindow", "Horizontal.TPanedwindow"):
            s.layout(style, [("Wow.bg", {"sticky": "nswe"})])
        s.layout("Vertical.Sash", [("Wow.bg", {"sticky": "nswe", "children": [("Sash.vgrip", {"sticky": "nswe"})]})])
        s.layout("TLabel", [("Wow.bg", {"sticky": "nswe", "children": [
            ("Label.padding", {"sticky": "nswe", "children": [("Label.label", {"sticky": "nswe"})]})]})])
        for style in ("TCheckbutton", "TRadiobutton"):
            s.layout(style, [("Wow.bg", {"sticky": "nswe", "children": s.layout(style)})])
        s.layout("Treeview", [("Wow.listbg", {"sticky": "nswe", "children": [
            ("Treeview.padding", {"sticky": "nswe", "children": [("Treeview.treearea", {"sticky": "nswe"})]})]})])
        # rows are see-through; a selected one gets the gold quest-log glow
        # drawn once per row at its left edge (sticky "w"), never tiled: see build_kit
        s.element_create("Wow.row", "image", im["clear"], ("selected", im["sel"]), sticky="w")
        s.layout("Treeview.Row", [("Wow.row", {"sticky": "nswe"})])
        s.layout("Heading", [("Wow.bg", {"sticky": "nswe"}), ("Treeheading.border", {"sticky": "nswe", "children": [
            ("Treeheading.padding", {"sticky": "nswe", "children": [
                ("Treeheading.image", {"side": "right", "sticky": ""}),
                ("Treeheading.text", {"sticky": "we"})]})]})])
        s.layout("Vertical.TScrollbar", [("Wow.listbg", {"sticky": "ns", "children": [
            ("Wow.uparrow", {"side": "top", "sticky": ""}), ("Wow.downarrow", {"side": "bottom", "sticky": ""}),
            ("Wow.thumb", {"sticky": "nswe"})]})])
        w = PALETTES["warcraft"]
        w.update(entry_field=self.kit["entry_field"], bg=self.kit["bg_color"], field=self.kit["list_color"],
                 log_bg=self.kit["parchment_color"])
        self.wow_theme_ready = True
        return True

    # ------------------------------------------------------------ plumbing
    def log(self, msg):
        self.q.put(("log", str(msg)))

    def _drain(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.logbox.append(payload)
                elif kind == "call":
                    try:
                        payload()
                    except Exception as e:  # one failing callback must not stop the pump: nothing would update again
                        self.logbox.append(f"! Internal error: {e!r}")
        except queue.Empty:
            pass
        finally:
            self.root.after(100, self._drain)

    def ui(self, fn):
        self.q.put(("call", fn))

    def run_bg(self, label, work, done=None):
        if self.busy:
            return
        if not self.mgr and not self._init_manager():
            self.setup()
            return
        self.busy = True
        self.status.set(label + "…")
        for b in self.buttons:
            b.state(["disabled"])

        def runner():
            result, err = None, None
            try:
                result = work()
            except wowam.WowamError as e:
                err = str(e)
            except Exception as e:  # keep the GUI alive on unexpected errors
                err = f"Unexpected error: {e!r}"

            def finish():
                self.busy = False
                for b in self.buttons:
                    b.state(["!disabled"])
                if err:
                    msg = err + ("  — open Settings to check your CurseForge key." if "(403)" in err else "")
                    self.log(f"! {msg}")
                    self.status.set(msg)
                else:
                    self.status.set("Ready")
                    if done:
                        done(result)
                self.refresh_list()
            self.ui(finish)

        threading.Thread(target=runner, daemon=True).start()

    def _init_manager(self) -> bool:
        try:
            self.mgr = wowam.Manager(self.cfg, log=self.log)
            return True
        except wowam.WowamError as e:
            self.mgr = None
            self.status.set(str(e))
            return False

    # ------------------------------------------------------------ wowam's own updates
    def check_app_update(self, force=False):
        """The quiet daily check (or Settings' "Check now" when force): shows the banner if a newer wowam exists."""
        def bg():
            info = err = None
            try:
                info = wowam.newer_release() if force else wowam.check_self_update(self.cfg)
            except wowam.WowamError as e:
                err = str(e)
            self.ui(lambda: self._app_update_checked(info, err, force))
        threading.Thread(target=bg, daemon=True).start()

    def _app_update_checked(self, info, err, force):
        if err or not info:
            if force:
                if err:
                    messagebox.showerror("wowam", err)
                else:
                    messagebox.showinfo("wowam", f"wowam {wowam.__version__} is the latest version.")
            return
        self.update_info = info
        self.show_banner(info)

    def show_banner(self, info):
        for w in self.banner.winfo_children():
            w.destroy()
        ttk.Label(self.banner, style="Banner.TLabel",
                  text=f"wowam {info['version']} is available (you have {wowam.__version__}).").pack(side="left")
        ttk.Button(self.banner, text="✕", width=3, command=self.hide_banner).pack(side="right")
        ttk.Button(self.banner, text="Skip this version", command=self.skip_app_update).pack(side="right", padx=4)
        if wowam.FROZEN and info.get("exe_url") and info.get("sha_url"):
            ttk.Button(self.banner, text="Release notes", command=lambda: webbrowser.open(info["page"])).pack(
                side="right", padx=4)
            ttk.Button(self.banner, text="Update now", command=self.do_app_update).pack(side="right", padx=4)
        else:  # running from source: replacing our own files isn't something we do
            ttk.Button(self.banner, text="Open download page", command=lambda: webbrowser.open(info["page"])).pack(
                side="right", padx=4)
        self.banner.pack(fill="x", before=self.bar)

    def hide_banner(self):
        self.banner.pack_forget()

    def skip_app_update(self):
        if self.update_info:
            self.cfg["skipped_version"] = self.update_info["version"]
            wowam.update_config_file(skipped_version=self.cfg["skipped_version"])
        self.hide_banner()

    def _lock(self, on: bool):
        self.busy = on
        for b in self.buttons:
            b.state(["disabled" if on else "!disabled"])

    def do_app_update(self):
        info = self.update_info
        if not info:
            return
        if self.busy:
            return messagebox.showinfo("wowam", "Please wait for the current task to finish first.")
        if not messagebox.askyesno("Update wowam", f"Download wowam {info['version']} and restart now?\n\n"
                                   "Your settings and installed addons are not affected."):
            return
        self._lock(True)
        self.status.set("Updating wowam…")

        def bg():
            err = None
            try:
                wowam.apply_self_update(info, log=self.log)
            except wowam.WowamError as e:
                err = str(e)
            except Exception as e:  # keep the GUI alive on unexpected errors
                err = f"Unexpected error: {e!r}"
            self.ui(lambda: self._app_update_done(err))
        threading.Thread(target=bg, daemon=True).start()

    def _app_update_done(self, err):
        self._lock(False)
        if err:
            self.log(f"! {err}")
            self.status.set(err)
            return messagebox.showerror("Update failed", f"{err}\n\nThe version you have was kept.")
        wowam.relaunch()
        self.root.destroy()

    def _tick(self):
        try:
            self._tick_once()
        finally:
            self.root.after(30_000, self._tick)

    def _tick_once(self):
        if time.time() >= self.next_app_check and not self.update_info:
            self.next_app_check = time.time() + 3600  # the 24h throttle lives in wowam.check_self_update
            self.check_app_update()
        if str(self.cfg.get("theme") or "auto").lower() == "auto":
            self.apply_theme()  # follows the OS if it flips between light and dark while we're open
        if self.mgr and not self.busy and self.mgr.reload_state():
            self.refresh_list()  # another wowam (the scheduled updater) changed things
        mins = self._auto_minutes()
        if mins > 0 and self.mgr and not self.busy and time.time() >= self.next_check:
            if self.cfg.get("auto_update"):
                self.update_all(auto=True)
            else:
                self.check()

    def _auto_minutes(self) -> int:
        try:
            return int(self.cfg.get("auto_check_minutes") or 0)
        except (TypeError, ValueError):  # a hand-edited config
            return 0

    def _schedule_next(self):
        mins = self._auto_minutes()
        self.next_check = time.time() + mins * 60 if mins > 0 else float("inf")

    # ------------------------------------------------------------ list
    def refresh_list(self):
        sel = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        if not self.mgr:
            return
        items = sorted(self.mgr.installed.items(), key=lambda kv: kv[1].get("name", "").lower())
        n_upd = 0
        for mid, e in items:
            if e.get("disabled"):
                status, tag = "Disabled", "disabled"
            elif e.get("pinned"):
                status, tag = "Pinned", "pinned"
            elif mid in self.pending:
                manual = self.pending[mid].get("blocked")
                status, tag = ("Update: download manually" if manual else "Update available"), "update"
                n_upd += 1
            elif e.get("file_id") is None and not e.get("manual") and e.get("source") != "github":
                status, tag = "Needs sync", "update"
            else:
                status, tag = "Up to date", ""
            self.tree.insert("", "end", iid=mid, text=" " + e.get("name", mid), image=self.icon_for(mid),
                             values=(e.get("version", ""), status, e.get("channel") or "default"), tags=(tag,))
        for iid in sel:
            if self.tree.exists(iid):
                self.tree.selection_add(iid)
        self.root.title(f"WoW Addon Manager — {len(items)} addons" + (f", {n_upd} updates" if n_upd else ""))
        self.want_icons([(mid, e.get("folders") or [], None) for mid, e in items])
        self._sync_toolbar()
        self.details = [d for d in self.details if d.win.winfo_exists()]
        for d in self.details:
            d.refresh()

    # ------------------------------------------------------------ icons
    def icon_for(self, key):
        return self.icon_photos.get(key) or self.blank_icon

    def want_icons(self, wants):
        """wants: [(key, folders, logo_url)]. Finds missing icons on a worker thread (cache, then the .toc's
        IconTexture, then the CurseForge logo); rows pick them up as they arrive."""
        todo = [w for w in wants if w[0] not in self.icon_photos and w[0] not in self.icon_busy]
        if not todo:
            return
        self.icon_busy.update(w[0] for w in todo)
        addons = self.mgr.addons if self.mgr else None
        cf = self.mgr.cf if self.mgr else None

        def bg():
            left = []
            for key, folders, url in todo:
                img = self.icons.cached(key)
                if img or self.icons.recently_missed(key):
                    self.ui(lambda k=key, i=img: self._set_icon(k, i))
                else:
                    left.append((key, folders, url))
            need = [int(k) for k, _, u in left if not u and k.isdigit()]
            logos = {}
            if need and cf:
                try:
                    logos = {str(m["id"]): wowam_art.logo_url(m) for m in cf.mods(need)}
                except wowam.WowamError:
                    logos = None  # offline: try again next time rather than remember "no icon"
            for key, folders, url in left:
                url = url or (logos or {}).get(key)
                try:
                    img = self.icons.fetch(key, addons, folders, url, remember_miss=logos is not None)
                except Exception:  # a broken image must not take the list down
                    img = None
                self.ui(lambda k=key, i=img: self._set_icon(k, i))
        threading.Thread(target=bg, daemon=True).start()

    def _set_icon(self, key, img):
        self.icon_busy.discard(key)
        if img is None:
            if not self.kit:
                return
            img = self.kit["question"]  # the game's "no icon" icon
        try:
            frame = self.kit["slot"] if self.kit and self.theme_name == "warcraft" else None
            photo = tk.PhotoImage(master=self.root, data=wowam_art.framed(img, ICON, frame).tk_data())
        except (tk.TclError, wowam_art.ImageError):
            return
        self.icon_photos[key] = photo
        self.icon_trees = [t for t in self.icon_trees if t.winfo_exists()]
        for t in self.icon_trees:
            if t.exists(key):
                t.item(key, image=photo)
        for d in self.details:
            if d.key == key and d.win.winfo_exists():
                d.icon.configure(image=photo)

    def selected(self):
        return list(self.tree.selection()) if self.mgr else []

    # ------------------------------------------------------------ actions
    def check(self):
        def work():
            return self.mgr.check_updates()

        def done(pending):
            self.pending = {p["id"]: p for p in pending}
            self.log(f"[{time.strftime('%H:%M')}] {len(pending)} update(s) available."
                     if pending else f"[{time.strftime('%H:%M')}] Everything is up to date.")
            for p in pending:
                if p["blocked"]:
                    self.log("  ! " + self.mgr.manual_notice(p).replace("`wowam install-file <zip>`", "“Install from file…”"))
            self.manual_refresh()
        self._schedule_next()
        self.run_bg("Checking for updates", work, done)

    def update_all(self, auto=False):
        self._schedule_next()
        self.run_bg("Updating" + (" (auto)" if auto else ""), lambda: self.mgr.update(),
                    lambda r: self._after_update(None, auto, r))

    def update_selected(self):
        ids = self.selected()
        if not ids:
            return messagebox.showinfo("Update", "Select one or more addons first.")
        self.run_bg("Updating selected", lambda: self.mgr.update(ids),
                    lambda r: self._after_update(ids, result=r))

    def _after_update(self, ids=None, auto=False, result=None):
        """Automatic updates are done; hand-download ones are still pending, so keep them and show them.
        So are the ones that failed (result = Manager.update's (ok, failed))."""
        failed = result[1] if result else []
        for i in list(self.pending):
            name = self.pending[i]["entry"].get("name", "")
            if (ids is None or i in ids) and not self.pending[i].get("blocked") and \
                    not any(f.startswith(name + ": ") for f in failed):
                del self.pending[i]
        if failed:
            self.status.set(f"{len(failed)} update(s) failed; see the log.")
        if not auto and any(p.get("blocked") for p in self.pending.values()):
            self.open_manual()

    def remove(self):
        ids = self.selected()
        if not ids:
            return
        names = ", ".join(self.mgr.installed[i]["name"] for i in ids)
        if messagebox.askyesno("Remove", f"Uninstall {names}?\nTheir folders will be deleted."):
            def done(_):
                for i in ids:
                    self.pending.pop(i, None)
                self.manual_refresh()
            self.run_bg("Removing", lambda: [self.mgr.remove(i) for i in ids], done)

    def toggle_enabled(self):
        """Switch the selected addons off (or, if they all are off, back on) without uninstalling them."""
        ids = [i for i in self.selected() if i in self.mgr.installed]
        if not ids:
            return
        enable = all(self.mgr.installed[i].get("disabled") for i in ids)

        def work():
            for i in ids:
                try:
                    self.mgr.set_enabled(i, enable)
                except wowam.WowamError as e:  # one locked addon shouldn't stop the rest
                    self.log(f"! {e}")
        self.run_bg("Enabling" if enable else "Disabling", work, lambda _: [self.pending.pop(i, None) for i in ids])

    def toggle_pin(self):
        try:
            for i in self.selected():
                self.mgr.set_pinned(i, not self.mgr.installed[i].get("pinned"))
        except (wowam.WowamError, KeyError) as e:
            self.log(f"! {e}")
            self.status.set(str(e))
        self.refresh_list()

    def scan(self, then_check=False):
        self.run_bg("Scanning AddOns folder", self.mgr.scan, (lambda _: self.check()) if then_check else None)

    def setup(self):
        """Guided first-run setup (key -> WoW folder -> finish). Settings stays available for details."""
        SetupWizard(self)

    def install_from_file(self):
        """For addons whose author blocks third-party downloads: install the zip the user downloaded."""
        if not self.mgr and not self._init_manager():
            return self.setup()
        paths = filedialog.askopenfilenames(title="Pick the downloaded addon zip(s)",
                                            filetypes=[("Addon zip", "*.zip"), ("All files", "*.*")])
        if paths:
            self._install_zips(paths)

    def _install_zips(self, paths):
        """Install hand-downloaded zips, then re-check so their "Update available" rows clear."""
        def work():
            for p in paths:
                try:
                    self.mgr.install_local(p, delete_zip=True)
                except wowam.WowamError as e:  # one bad zip shouldn't stop the rest
                    self.log(f"! {os.path.basename(p)}: {e}")
            return self.mgr.check_updates()  # what is still outdated after installing

        def done(pending):
            self.pending = {p["id"]: p for p in pending}
            self.manual_refresh()
        self.run_bg("Installing from file", work, done)

    def open_manual(self):
        """Addons whose authors block third-party downloads: open each file's page, then install the zip here."""
        if not self.mgr and not self._init_manager():
            return self.setup()
        if getattr(self, "manual_win", None) and self.manual_win.winfo_exists():
            self.manual_win.lift()
            return self.manual_refresh()
        win = self.manual_win = tk.Toplevel(self.root)
        self.style_window(win)
        win.title("Manual downloads")
        win.geometry("760x380")
        win.minsize(560, 260)
        f = ttk.Frame(win, padding=12)
        f.pack(fill="both", expand=True)
        ttk.Label(f, wraplength=720, justify="left",
                  text="These authors don't allow other programs to download their addons. Open each page and download "
                       "the zip: wowam installs it when it lands in your Downloads folder (or choose “Install zip(s)…”), "
                       "then keeps tracking it.").pack(anchor="w")
        # Buttons and message are packed (from the bottom) before the list, so a short window
        # shrinks the list instead of cutting off the buttons.
        row = ttk.Frame(f)
        row.pack(side="bottom", fill="x", pady=(8, 0))
        self.manual_msg = tk.StringVar()
        ttk.Label(f, textvariable=self.manual_msg).pack(side="bottom", anchor="w")
        box = ttk.Frame(f)
        box.pack(fill="both", expand=True, pady=8)
        tree = self.manual_tree = ttk.Treeview(box, columns=("have", "new"), selectmode="extended", height=8)
        self.icon_trees.append(tree)
        for col, text, w in (("#0", "Addon", 240), ("have", "Installed", 200), ("new", "Download this file", 240)):
            tree.heading(col, text=text)
            tree.column(col, width=w, stretch=(col == "#0"))
        sb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        ttk.Button(row, text="Open download page", command=self.manual_open_pages).pack(side="left")
        ttk.Button(row, text="Open all", command=lambda: self.manual_open_pages(all_rows=True)).pack(side="left", padx=4)
        ttk.Button(row, text="Install zip(s)…", command=self.manual_install).pack(side="left", padx=(16, 0))
        ttk.Button(row, text="Close", command=win.destroy).pack(side="right")
        tree.bind("<Double-1>", lambda e: self.manual_open_pages())
        self.manual_refresh()
        # Open tall enough for everything (themed buttons and icon rows are taller than the defaults).
        win.update_idletasks()
        win.geometry(f"{max(760, win.winfo_reqwidth())}x{max(380, win.winfo_reqheight())}")
        if not self.pending and not self.busy:  # nothing checked yet this session
            self.check()

    def _manual_items(self):
        return {i: p for i, p in self.pending.items() if p.get("blocked")}

    def manual_refresh(self):
        if not hasattr(self, "manual_tree"):
            return
        win = getattr(self, "manual_win", None)
        if not win or not win.winfo_exists():
            return
        tree = self.manual_tree
        tree.delete(*tree.get_children())
        for i, p in self._manual_items().items():
            tree.insert("", "end", iid=i, text=" " + p["entry"].get("name", i), image=self.icon_for(i),
                        values=(p["entry"].get("version", ""), p["latest_version"]))
        n = len(tree.get_children())
        self.manual_msg.set("Everything is up to date." if not n else
                            f"{n} addon(s) need a manual download. Double-click a row to open its page.")

    def manual_open_pages(self, all_rows=False):
        items = self._manual_items()
        ids = list(items) if all_rows else list(self.manual_tree.selection())
        if not ids:
            return self.manual_msg.set("Select an addon first (or use “Open all”).")
        for i in ids[:10]:
            if i in items:
                p = items[i]
                webbrowser.open(self.mgr.manual_url(p))
                self.watch_download(i, p["entry"].get("name", i), [index_file_name(p.get("mod"), p.get("latest_file_id"))])

    def manual_install(self):
        paths = filedialog.askopenfilenames(parent=self.manual_win, title="Pick the downloaded addon zip(s)",
                                            filetypes=[("Addon zip", "*.zip"), ("All files", "*.*")])
        if paths and not self.busy:
            self._install_zips(paths)

    def _install_refs(self, refs):
        """Worker-thread install; a blocked addon opens its CurseForge page for a manual download."""
        failed = []
        for r in refs:
            try:
                if "github.com/" in r:
                    self.mgr.install_github(r)
                else:
                    self.mgr.install(r)
            except wowam.ManualDownload as e:
                self.log(f"! {e}".replace("wowam install-file <downloaded.zip>", "“Install from file…”"))
                url = next((w for w in str(e).split() if w.startswith("https://")), "").rstrip(",.")
                if url:
                    if e.file and "/files/" not in url:
                        url = f"{url.rstrip('/')}/files/{e.file['id']}"  # straight to the file to download
                    webbrowser.open(url)
                    if e.mod:
                        self.ui(lambda m=e.mod, f=e.file: self.watch_download(
                            str(m["id"]), m.get("name", ""), [(f or {}).get("fileName")]))
            except wowam.WowamError as e:  # the others still get their turn
                if len(refs) == 1:
                    raise
                failed.append(r)
                self.log(f"! {r}: {e}")
        if failed:
            raise wowam.WowamError(f"{len(failed)} of {len(refs)} could not be installed; see the log.")

    def open_details_selected(self):
        ids = self.selected()
        if not ids:
            return messagebox.showinfo("Details", "Select an addon first.")
        for i in ids[:3]:
            self.open_details(i)

    def open_details(self, key, mod=None):
        """The addon's description, latest file, changelog and install/download button, in a window of its own."""
        if not self.mgr and not self._init_manager():
            return self.setup()
        for d in self.details:
            if d.key == str(key) and d.win.winfo_exists():
                d.win.deiconify()
                d.win.lift()
                return d
        return DetailsWindow(self, str(key), mod)

    # ------------------------------------------------------------ hand downloads
    def watch_download(self, key, name, file_names=()) -> bool:
        """Wait for a zip the user is downloading in their browser and install it once it's complete."""
        folder = wowam.downloads_dir(self.cfg)
        if not folder:
            self.log("! Couldn't find your Downloads folder (pick one in Settings); once the zip is downloaded, "
                     "use “Install from file…”.")
            return False
        saved = self.cfg.get("downloads_dir")
        if saved and not os.environ.get("WOWAM_DOWNLOADS_DIR") and not Path(saved).expanduser().is_dir():
            self.log(f"! The Downloads folder set in Settings ({saved}) isn't there right now; using {folder}.")
        if self.dl_watch is None:
            self.dl_watch = wowam.DownloadWatch(folder)
        else:
            self.dl_watch.move(folder)  # the folder may have been changed in Settings
        self.dl_watch.expect(str(key), name, [f for f in file_names if f])
        self.log(f"  · Waiting for {name or key} in {self.dl_watch.folder}; it installs when the download finishes.")
        if not self._dl_polling:
            self._dl_polling = True
            self.root.after(1500, self._poll_downloads)
        return True

    def _poll_downloads(self):
        try:
            self._poll_downloads_once()
        except Exception as e:
            self.log(f"! Internal error while watching for downloads: {e!r}")
        w = self.dl_watch
        if (w and w.active) or self.dl_queue:
            self.root.after(1500, self._poll_downloads)
        else:
            self._dl_polling = False

    def _poll_downloads_once(self):
        w = self.dl_watch
        for path, key in (w.poll() if w else []):
            if key:
                self.dl_queue.append(str(path))
            elif messagebox.askyesno("Install downloaded zip?",
                                     f"{path.name} just finished downloading. Is it an addon you want wowam to "
                                     f"install? (The zip is deleted after it installs.)", parent=self.root):
                self.dl_queue.append(str(path))
        if self.dl_queue and not self.busy:
            paths, self.dl_queue = self.dl_queue, []
            self._install_zips(paths)

    # ------------------------------------------------------------ install dialog
    def open_install(self):
        if not self.mgr and not self._init_manager():
            return self.setup()
        win = tk.Toplevel(self.root)
        self.style_window(win)
        win.title("Browse and install addons")
        win.geometry("780x540")
        win.transient(self.root)
        top = ttk.Frame(win, padding=(8, 8, 8, 2))
        top.pack(fill="x")
        term = tk.StringVar()
        ent = ttk.Entry(top, textvariable=term)
        ent.pack(side="left", fill="x", expand=True)
        ent.focus_set()
        sorts = {"Most popular": "popular", "Recently updated": "updated", "Most downloaded": "downloads"}
        browse_bar = ttk.Frame(win, padding=(8, 2, 8, 4))
        browse_bar.pack(fill="x")
        ttk.Label(browse_bar, text="Browse:").pack(side="left")
        sort_var = tk.StringVar(value="Most popular")
        sort_box = ttk.Combobox(browse_bar, textvariable=sort_var, values=list(sorts), state="readonly", width=18)
        sort_box.pack(side="left", padx=6)
        tree = ttk.Treeview(win, columns=("dl", "summary"), selectmode="extended")
        self.icon_trees.append(tree)
        tree.heading("#0", text="Name"); tree.heading("dl", text="Downloads"); tree.heading("summary", text="Summary")
        tree.column("#0", width=230); tree.column("dl", width=90, anchor="e"); tree.column("summary", width=420)
        tree.pack(fill="both", expand=True, padx=8)
        info = tk.StringVar(value="Loading popular addons…")
        ttk.Label(win, textvariable=info, padding=8, wraplength=740, justify="left").pack(fill="x")
        state = {"gen": 0, "index": 0}  # gen drops results from a request the user has since replaced
        shown_mods: dict = {}           # item id -> mod, for the page button and right-click menu

        def fill(mods, append):
            if not append:
                tree.delete(*tree.get_children())
                shown_mods.clear()
            for h in mods:
                iid = str(h["id"])
                if tree.exists(iid):
                    continue
                shown_mods[iid] = h
                mark = "  ✓" if iid in self.mgr.installed else ""
                if h.get("allowModDistribution") is False:
                    mark += "  (manual download)"
                tree.insert("", "end", iid=iid, text=" " + h["name"] + mark, image=self.icon_for(iid),
                            values=(f"{h.get('downloadCount', 0):,.0f}", h.get("summary", "")))
            self.want_icons([(str(h["id"]), (), wowam_art.logo_url(h)) for h in mods])

        def run(work, append, describe):
            state["gen"] += 1
            gen = state["gen"]
            more_btn.state(["disabled"])
            info.set("Loading…")

            def bg():
                try:
                    r = work()
                except wowam.WowamError as e:
                    return self.ui(lambda: win.winfo_exists() and gen == state["gen"] and info.set(str(e)))

                def show():
                    if not win.winfo_exists() or gen != state["gen"]:
                        return
                    fill(r["mods"], append)
                    state["index"] += len(r["mods"])
                    more_btn.state(["!disabled" if r.get("more") else "disabled"])
                    note = (" Your CurseForge key can't browse the whole catalogue, so this is CurseForge's "
                            "featured list." if r.get("limited") else "")
                    if r.get("local"):
                        note += (f" Your key can't search by name, so I looked through the {r['scanned']} most "
                                 f"popular addons." + (" Less popular ones may be missing: paste an ID or "
                                                       "CurseForge URL and press Install." if r.get("truncated") else ""))
                    info.set(f"{describe(len(tree.get_children()))}{note}  Double-click an addon for its details. "
                             f"“Manual download” addons open their CurseForge page; wowam installs the zip once "
                             f"it's in your Downloads folder.")
                self.ui(show)
            threading.Thread(target=bg, daemon=True).start()

        def browse(append=False):
            if not append:
                state["index"] = 0
            idx, kind = state["index"], sorts[sort_var.get()]
            run(lambda: self.mgr.cf.browse(kind, self.mgr.flavor, 25, idx), append,
                lambda n: f"{n} addons shown ({sort_var.get().lower()}).")

        def do_search(*_):
            t = term.get().strip()
            if not t:
                return browse()
            run(lambda: {**self.mgr.cf.search_any(t, flavor=self.mgr.flavor), "more": False}, False,
                lambda n: f"{n} result(s) for “{t}”.")

        def on_sort(*_):
            term.set("")
            browse()

        def do_install():
            refs = list(tree.selection()) or ([term.get().strip()] if term.get().strip() else [])
            if not refs:
                return
            if self.busy:  # run_bg would drop it without a word
                return info.set("wowam is busy with another task; try again when it has finished.")
            win.destroy()
            self.run_bg("Installing", lambda: self._install_refs(refs))

        def page_url(iid):
            m = shown_mods.get(iid) or {}
            return (m.get("links") or {}).get("websiteUrl") or (
                f"https://www.curseforge.com/wow/addons/{m['slug']}" if m.get("slug") else None)

        def open_pages():
            urls = [u for u in (page_url(i) for i in tree.selection()[:3]) if u]  # a few at most, not a tab flood
            if not urls:
                info.set("Select an addon first.")
            for u in urls:
                webbrowser.open(u)

        def details(iid=None):
            ids = [iid] if iid else list(tree.selection())[:3]
            if not ids:
                return info.set("Select an addon first.")
            for i in ids:
                self.open_details(i, shown_mods.get(i))

        def copy_ids():
            win.clipboard_clear()
            win.clipboard_append(" ".join(tree.selection()))

        more_btn = ttk.Button(browse_bar, text="Load more", command=lambda: browse(append=True))
        more_btn.pack(side="left")
        ttk.Button(browse_bar, text="Details…", command=details).pack(side="right")

        p = self.pal
        menu = tk.Menu(win, tearoff=0, background=p["field"], foreground=p["fg"], activebackground=p["sel"],
                       activeforeground=p["sel_fg"], borderwidth=0)
        menu.add_command(label="Details…", command=details)
        menu.add_command(label="Open CurseForge page", command=open_pages)
        menu.add_command(label="Install", command=do_install)
        menu.add_command(label="Copy project ID", command=copy_ids)

        def on_right_click(event):
            iid = tree.identify_row(event.y)
            if not iid:
                return
            if iid not in tree.selection():
                tree.selection_set(iid)
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
        for seq in (("<Button-2>", "<Control-Button-1>", "<Button-3>") if sys.platform == "darwin" else ("<Button-3>",)):
            tree.bind(seq, on_right_click)  # macOS reports the right/secondary click differently

        ent.bind("<Return>", do_search)
        sort_box.bind("<<ComboboxSelected>>", on_sort)
        tree.bind("<Double-1>", lambda e: tree.identify_row(e.y) and details(tree.identify_row(e.y)))
        ttk.Button(top, text="Search", command=do_search).pack(side="left", padx=4)
        ttk.Button(top, text="Install", command=do_install).pack(side="left")
        browse()

    # ------------------------------------------------------------ settings
    def open_settings(self):
        win = tk.Toplevel(self.root)
        self.style_window(win)
        win.title("Settings")
        win.transient(self.root)
        f = ttk.Frame(win, padding=12)
        f.pack(fill="both", expand=True)
        v = {
            "theme": tk.StringVar(value=str(self.cfg.get("theme") or "auto")),
            "api_key": tk.StringVar(value=self.cfg.get("api_key", "")),
            "addons_dir": tk.StringVar(value=self.cfg.get("addons_dir", "")),
            "flavor": tk.StringVar(value=str(self.cfg.get("flavor", "auto"))),
            "channel": tk.StringVar(value=self.cfg.get("channel", "release")),
            "auto_check_minutes": tk.StringVar(value=str(self.cfg.get("auto_check_minutes", 60))),
            "auto_update": tk.BooleanVar(value=bool(self.cfg.get("auto_update"))),
            "install_dependencies": tk.BooleanVar(value=bool(self.cfg.get("install_dependencies", True))),
            "check_for_updates": tk.BooleanVar(value=bool(self.cfg.get("check_for_updates", True))),
            # shown as the folder in use; saved as "" (follow the system) unless the user picked another one
            "downloads_dir": tk.StringVar(value=str(self.cfg.get("downloads_dir") or wowam.downloads_dir(self.cfg) or "")),
        }
        shown_downloads = v["downloads_dir"].get()
        shown = {k: var.get() for k, var in v.items()}
        auto_downloads = wowam.downloads_dir()
        r = 0

        def row(label, widget, extra=None):
            nonlocal r
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=3)
            widget.grid(row=r, column=1, sticky="ew", pady=3)
            if extra:
                extra.grid(row=r, column=2, padx=(4, 0))
            r += 1

        row("CurseForge API key", ttk.Entry(f, textvariable=v["api_key"], show="•", width=56),
            ttk.Button(f, text="Get key", command=lambda: webbrowser.open("https://console.curseforge.com")))

        def browse():
            d = filedialog.askdirectory(title="Select your Interface/AddOns folder")
            if d:
                v["addons_dir"].set(d)

        def detect():
            found = wowam.detect_addons_dirs()
            if not found:
                return messagebox.showinfo("Detect", "No WoW install found automatically. Use Browse.", parent=win)
            pick = next((d for d in found if "_forever_" in d.parts),
                        next((d for d in found if "_retail_" in d.parts), found[0]))
            v["addons_dir"].set(str(pick))
            if len(found) > 1:
                messagebox.showinfo("Detect", "Found:\n" + "\n".join(map(str, found)) + f"\n\nUsing {pick}", parent=win)

        dir_row = ttk.Frame(f)
        ttk.Entry(dir_row, textvariable=v["addons_dir"], width=46).pack(side="left", fill="x", expand=True)
        ttk.Button(dir_row, text="Browse", command=browse).pack(side="left", padx=2)
        row("AddOns folder", dir_row, ttk.Button(f, text="Detect", command=detect))

        def browse_downloads():
            d = filedialog.askdirectory(parent=win, title="Folder your browser saves downloads to",
                                        initialdir=v["downloads_dir"].get() or None)
            if d:
                v["downloads_dir"].set(str(Path(d)))

        dl_row = ttk.Frame(f)
        ttk.Entry(dl_row, textvariable=v["downloads_dir"], width=46).pack(side="left", fill="x", expand=True)
        ttk.Button(dl_row, text="Browse", command=browse_downloads).pack(side="left", padx=2)
        row("Downloads folder (watched for addon zips)", dl_row,
            ttk.Button(f, text="Default", command=lambda: v["downloads_dir"].set(str(auto_downloads or ""))))
        row("Game flavor", ttk.Combobox(f, textvariable=v["flavor"], values=["auto", "forever", "retail", "classic"]))
        row("Release channel", ttk.Combobox(f, textvariable=v["channel"], values=list(wowam.CHANNELS), state="readonly"))
        def pick_font():
            path = filedialog.askopenfilename(parent=win, title="Pick WoW's font file (FRIZQT__.TTF)",
                                              filetypes=[("Font", "*.ttf *.otf"), ("All files", "*.*")])
            if not path:
                return
            family = wowam_art.ttf_family(path)
            if not family:
                return messagebox.showerror("Font", "That doesn't look like a font file.", parent=win)
            dest = wowam_art.fonts_dir() / Path(path).name
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                for old in dest.parent.glob("*"):
                    old.unlink()
                dest.write_bytes(Path(path).read_bytes())
            except OSError as e:
                return messagebox.showerror("Font", str(e), parent=win)
            self.wow_family = wow_font_family(self.root, self.cfg.get("addons_dir") or None)
            self.apply_theme(force=True)
            messagebox.showinfo("Font", f"Using {self.wow_family} for the Warcraft look.", parent=win)

        row("Theme", ttk.Combobox(f, textvariable=v["theme"], values=list(wowam.THEMES), state="readonly"),
            ttk.Button(f, text="WoW font…", command=pick_font))
        row("Auto-check every (min, 0 = off)", ttk.Entry(f, textvariable=v["auto_check_minutes"], width=8))
        row("", ttk.Checkbutton(f, text="Install updates automatically (not just notify)", variable=v["auto_update"]))
        row("", ttk.Checkbutton(f, text="Install required dependencies", variable=v["install_dependencies"]))
        row("", ttk.Checkbutton(f, text="Check for new versions of wowam (once a day)", variable=v["check_for_updates"]),
            ttk.Button(f, text="Check now", command=lambda: self.check_app_update(force=True)))

        bg_frame = ttk.LabelFrame(f, text="Background updates (when this window is closed)", padding=8)
        bg_frame.grid(row=r, column=0, columnspan=3, sticky="ew", pady=(10, 4)); r += 1

        def sched():
            try:
                mins = max(15, int(v["auto_check_minutes"].get() or 60))
                messagebox.showinfo("Scheduled", wowam.schedule(mins), parent=win)
            except Exception as e:
                messagebox.showerror("Schedule failed", str(e), parent=win)

        def unsched():
            messagebox.showinfo("Removed", wowam.unschedule(), parent=win)
        ttk.Button(bg_frame, text="Enable system auto-update", command=sched).pack(side="left")
        ttk.Button(bg_frame, text="Disable", command=unsched).pack(side="left", padx=4)

        def save():
            if self.busy:  # saving swaps the manager a running task is using
                return messagebox.showinfo("Settings", "wowam is busy with another task; save again when it has "
                                           "finished.", parent=win)
            touched = {k for k, var in v.items() if var.get() != shown[k]}
            dl = v["downloads_dir"].get().strip()
            if dl != shown_downloads:  # untouched: keep what is saved, even a folder that is missing right now
                try:
                    dl = wowam.clean_downloads_dir(dl)
                except wowam.WowamError:
                    return messagebox.showerror("Settings", f"The Downloads folder doesn't exist:\n{dl}", parent=win)
                if dl and auto_downloads and Path(dl) == auto_downloads:
                    dl = ""  # the system's own folder: keep following it
                v["downloads_dir"].set(dl)
            else:
                v["downloads_dir"].set(self.cfg.get("downloads_dir") or "")
            for k, var in v.items():
                val = var.get()
                if k == "auto_check_minutes":
                    try:
                        val = max(0, int(val))
                    except ValueError:
                        val = 60
                if isinstance(val, str):
                    val = wowam.clean_api_key(val) if k == "api_key" else val.strip()
                    if k == "addons_dir" and val:  # absolute: the scheduled job starts in another folder
                        val = os.path.abspath(os.path.expanduser(val))
                self.cfg[k] = val
            try:
                # only what was changed here: self.cfg also holds a key that came from WOWAM_API_KEY
                wowam.set_config_values(**{k: self.cfg[k] for k in touched})
            except (wowam.WowamError, OSError) as e:
                return messagebox.showerror("Settings", f"Couldn't save the settings: {e}", parent=win)
            win.destroy()
            if self.dl_watch and self.dl_watch.active:  # downloads being waited for: look in the new folder
                folder = wowam.downloads_dir(self.cfg)
                if folder and folder != self.dl_watch.folder:
                    self.dl_watch.move(folder)
                    self.log(f"  · Now waiting for downloads in {folder}.")
            self.apply_theme()
            if self._init_manager():
                self.pending.clear()
                self.refresh_list()
                if not self.mgr.installed:
                    if messagebox.askyesno("Scan", "Adopt the addons already in this AddOns folder?"):
                        return self.scan()
                self.check()
            else:
                messagebox.showerror("Settings", self.status.get())

        ttk.Button(f, text="Setup wizard…", command=lambda: (win.destroy(), self.setup())).grid(
            row=r, column=0, sticky="w", pady=(10, 0))
        ttk.Button(f, text="Save", command=save).grid(row=r, column=1, sticky="e", pady=(10, 0))
        f.columnconfigure(1, weight=1)
        win.vars, win.save = v, save  # for tests
        return win


class DetailsWindow:
    """An addon's page inside wowam, from the CurseForge API rather than the website: its description (or a GitHub
    addon's release notes), the latest file for this game version and its changelog, and the matching action:
    Install, Update, or for addons whose author blocks third-party downloads, "Download on CurseForge" (the
    browser fetches the zip; App.watch_download installs it when it lands in the Downloads folder)."""
    MAX_IMGS, IMG_BYTES = 24, 4_000_000

    def __init__(self, app: "App", key: str, mod: dict | None = None):
        self.app, self.key = app, str(key)
        self.mod, self.file, self.release = mod, None, None
        self.html = {}           # "description" / "changelog" -> HTML, once loaded
        self.view = "description"
        self.gen = 0             # bumped per shown view, so images from an older view are dropped
        self.photos: list = []   # Tk forgets images nobody references
        self.links: dict = {}    # text tag -> url
        entry = app.mgr.installed.get(self.key, {})
        self.name = (mod or {}).get("name") or entry.get("name") or self.key
        win = self.win = tk.Toplevel(app.root)
        app.style_window(win)
        win.title(self.name)
        win.geometry("760x640")
        win.minsize(480, 360)

        head = ttk.Frame(win, padding=(12, 12, 12, 6))
        head.pack(fill="x")
        self.icon = ttk.Label(head, image=app.icon_for(self.key))
        self.icon.pack(side="left", anchor="n", padx=(0, 10))
        words = ttk.Frame(head)
        words.pack(side="left", fill="x", expand=True)
        ttk.Label(words, text=self.name, font=app.fonts["title"]).pack(anchor="w")
        self.meta = tk.StringVar(value="Loading…")
        self.meta_lbl = ttk.Label(words, textvariable=self.meta)
        self.meta_lbl.pack(anchor="w")
        self.summary = tk.StringVar(value=(mod or {}).get("summary", ""))
        ttk.Label(words, textvariable=self.summary, wraplength=640, justify="left").pack(anchor="w", pady=(4, 0))

        # bottom first, so a short window shrinks the text instead of cutting off the buttons
        row = ttk.Frame(win, padding=(12, 4, 12, 12))
        row.pack(side="bottom", fill="x")
        self.action = ttk.Button(row, text="…", command=self.do_action)
        self.action.pack(side="left")
        self.action.state(["disabled"])
        self.site_btn = ttk.Button(row, text="View on CurseForge", command=self.open_site)
        self.site_btn.pack(side="left", padx=6)
        ttk.Button(row, text="Close", command=win.destroy).pack(side="right")
        self.file_info = tk.StringVar()
        ttk.Label(win, textvariable=self.file_info, padding=(12, 2), wraplength=720, justify="left").pack(
            side="bottom", fill="x")

        tabs = ttk.Frame(win, padding=(12, 0, 12, 4))
        tabs.pack(fill="x")
        self.tab_btns = {"description": ttk.Button(tabs, text="Description", command=lambda: self.show("description")),
                         "changelog": ttk.Button(tabs, text="Changelog", command=lambda: self.show("changelog"))}
        for b in self.tab_btns.values():
            b.pack(side="left", padx=(0, 4))
        box = ttk.Frame(win, style="Panel.TFrame", padding=9 if app.wow_theme_ready and app.theme_name == "warcraft" else 0)
        box.pack(fill="both", expand=True, padx=12)
        self.box = box
        t = self.text = tk.Text(box, wrap="word", padx=16, pady=12, borderwidth=0, highlightthickness=0,
                                cursor="arrow", undo=False, height=10)
        sb = ttk.Scrollbar(box, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        t.pack(side="left", fill="both", expand=True)
        t.tag_bind("link", "<Enter>", lambda _e: t.configure(cursor="hand2"))
        t.tag_bind("link", "<Leave>", lambda _e: t.configure(cursor="arrow"))
        menu = tk.Menu(t, tearoff=0)
        menu.add_command(label="Copy", command=self.copy)
        t.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))
        self.fonts = {k: tkfont.Font(win) for k in ("body", "h1", "h2", "h3", "b", "i", "code")}
        self.restyle()
        self._set_text([("text", "Loading…", (), None)])
        app.details.append(self)
        self.load()

    # ------------------------------------------------------------ look
    def restyle(self):
        app, p = self.app, self.app.pal
        wow = app.theme_name == "warcraft"
        bg, fg = (p.get("log_bg", p["field"]), p.get("log_fg", p["fg"])) if wow else (p["field"], p["fg"])
        family = app.wow_family if wow else app.plain_fonts["TkTextFont"]
        self.fonts["body"].configure(family=family, size=11)
        for k, size in (("h1", 17), ("h2", 15), ("h3", 12)):
            self.fonts[k].configure(family=family, size=size, weight="bold")
        self.fonts["b"].configure(family=family, size=11, weight="bold")
        self.fonts["i"].configure(family=family, size=11, slant="italic")
        self.fonts["code"].configure(**tkfont.nametofont("TkFixedFont").actual())
        t = self.text
        t.configure(background=bg, foreground=fg, insertbackground=fg, selectbackground=p["sel"],
                    selectforeground=p["sel_fg"], font=self.fonts["body"])
        for k in ("h1", "h2", "h3", "b", "i", "code"):
            t.tag_configure(k, font=self.fonts[k])
        t.tag_configure("h1", spacing3=4)
        t.tag_configure("h2", spacing3=3)
        t.tag_configure("pre", font=self.fonts["code"], lmargin1=12, lmargin2=12)
        t.tag_configure("quote", lmargin1=24, lmargin2=24, foreground=p["muted"] if not wow else fg)
        t.tag_configure("li", lmargin2=22)
        t.tag_configure("u", underline=True)
        t.tag_configure("s", overstrike=True)
        t.tag_configure("link", foreground=p.get("link", p["accent"]), underline=True)
        t.tag_raise("link")
        self.meta_lbl.configure(foreground=p["muted"])

    # ------------------------------------------------------------ data
    def load(self):
        mgr, key = self.app.mgr, self.key
        entry = mgr.installed.get(key, {})

        def bg():
            try:
                if key.startswith("gh:"):
                    result = ("gh", wowam._github_latest(entry.get("repo") or key[3:]))
                else:
                    mod = mgr.cf.mod(int(key))
                    html = mgr.cf.description(mod["id"])
                    ch = wowam.CHANNELS.get(entry.get("channel") or "", mgr.channel)
                    fid = mgr.latest_file_id(mod, ch)
                    file = mgr.cf.files([fid])[0] if fid else None
                    result = ("cf", mod, html, file)
                err = None
            except (wowam.WowamError, ValueError) as e:
                result, err = None, str(e)
            except Exception as e:  # keep the window usable
                result, err = None, f"Unexpected error: {e!r}"
            self.app.ui(lambda: self._loaded(result, err))
        threading.Thread(target=bg, daemon=True).start()

    def _loaded(self, result, err):
        if not self.win.winfo_exists():
            return
        if err:
            self.meta.set("")
            self._set_text([("text", f"Couldn't load the details: {err}", (), None)])
            return self.refresh()
        if result[0] == "gh":
            rel = self.release = result[1]
            self.meta.set(f"GitHub release {rel.get('tag_name', '')} · {str(rel.get('published_at', ''))[:10]}")
            self.html["description"] = None
            self.tab_btns["changelog"].pack_forget()
            self.tab_btns["description"].configure(text="Release notes")
            self.site_btn.configure(text="View on GitHub")
        else:
            _, mod, html, file = result
            self.mod, self.file = mod, file
            self.html["description"] = html
            authors = ", ".join(a.get("name", "") for a in (mod.get("authors") or [])[:3] if a.get("name"))
            bits = [f"by {authors}" if authors else "", f"{mod.get('downloadCount', 0):,.0f} downloads",
                    f"updated {str(mod.get('dateModified', ''))[:10]}" if mod.get("dateModified") else ""]
            self.meta.set(" · ".join(b for b in bits if b))
            self.summary.set(mod.get("summary", ""))
            if not file:
                self.tab_btns["changelog"].state(["disabled"])
            self.app.want_icons([(self.key, self.app.mgr.installed.get(self.key, {}).get("folders") or (),
                                  wowam_art.logo_url(mod))])
        self.show("description")
        self.refresh()

    def show(self, view):
        self.view = view
        for k, b in self.tab_btns.items():
            b.state(["disabled" if k == view else "!disabled"])
        if view == "changelog" and not self.file:
            self.tab_btns["changelog"].state(["disabled"])
        if self.release is not None:
            body = (self.release.get("body") or "").strip() or "This release has no notes."
            return self._set_text([("text", body, (), None)])
        html = self.html.get(view)
        if html is None and view == "changelog":
            self._set_text([("text", "Loading…", (), None)])
            mod_id, fid = self.mod["id"], self.file["id"]

            def bg():
                try:
                    h = self.app.mgr.cf.changelog(mod_id, fid)
                except wowam.WowamError as e:
                    h = f"<p>Couldn't load the changelog: {e}</p>"
                self.app.ui(lambda: self._changelog(h))
            return threading.Thread(target=bg, daemon=True).start()
        runs = wowam.description_runs(html or "", base="https://www.curseforge.com/")
        if view == "changelog" and self.file:
            runs = [("text", (self.file.get("displayName") or self.file.get("fileName", "")) + "\n\n", ("h2",), None)] + runs
        self._set_text(runs or [("text", "The author hasn't written a description." if view == "description"
                                 else "No changelog for this file.", (), None)])

    def _changelog(self, html):
        if self.win.winfo_exists():
            self.html["changelog"] = html
            if self.view == "changelog":
                self.show("changelog")

    def _set_text(self, runs):
        t = self.text
        self.gen += 1
        self.photos.clear()
        for tag in self.links:
            t.tag_delete(tag)
        self.links.clear()
        t.configure(state="normal")
        t.delete("1.0", "end")
        for m in [m for m in t.mark_names() if m.startswith("img")]:
            t.mark_unset(m)
        imgs = []
        for r in runs:
            if r[0] == "text":
                t.insert("end", r[1], r[2] + self._link_tags(r[3]))
            elif len(imgs) < self.MAX_IMGS:
                mark = f"img{len(imgs)}"
                t.mark_set(mark, "end-1c")
                t.mark_gravity(mark, "left")
                imgs.append((mark, r[1], r[2], r[3], r[4] if len(r) > 4 else None))
            else:
                t.insert("end", f"[image{': ' + r[2] if r[2] else ''}]", self._link_tags(r[3] or r[1]))
        t.configure(state="disabled")
        t.yview_moveto(0)
        if imgs:
            self._load_images(imgs, self.gen)

    def _link_tags(self, url):
        if not url:
            return ()
        tag = f"href{len(self.links)}"
        self.links[tag] = url
        self.text.tag_bind(tag, "<Button-1>", lambda _e, u=url: webbrowser.open(u))
        return ("link", tag)

    def _load_images(self, imgs, gen):
        """Fetch the description's pictures on a worker thread. PNG and GIF go to Tk as they are (it decodes them
        natively, fast); baseline JPEG is decoded by wowam_art and handed over as PNG; anything else stays a link."""
        def bg():
            for mark, src, alt, href, size in imgs:
                if gen != self.gen:
                    return
                data = None
                try:
                    raw = wowam._http_get(src, self.IMG_BYTES)
                    if raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:6] in (b"GIF87a", b"GIF89a"):
                        data = base64.b64encode(raw).decode("ascii")
                    elif raw[:2] == b"\xff\xd8":
                        data = wowam_art.decode_jpeg(raw).tk_data()
                except Exception:  # a broken or unsupported picture becomes a link to it
                    data = None
                self.app.ui(lambda m=mark, d=data, a=alt, s=src, h=href, z=size: self._put_image(gen, m, d, a, s, h, z))
        threading.Thread(target=bg, daemon=True).start()

    def _text_width(self) -> int:
        """Room for a picture: the text area's width without its padding (a sensible guess before it is drawn)."""
        w = self.text.winfo_width()
        return max(160, (w if w > 1 else 680) - 2 * int(self.text.cget("padx")) - 8)

    def _put_image(self, gen, mark, data, alt, src, href, size=None):
        if gen != self.gen or not self.win.winfo_exists():
            return
        t = self.text
        t.configure(state="normal")
        try:
            photo = None
            if data:
                try:
                    photo = tk.PhotoImage(master=self.win, data=data)
                    # the size the page gave it (width/height/style), and never wider than the text
                    zoom, sub = image_scale(photo.width(), photo.height(), size, self._text_width())
                    if zoom > 1:
                        photo = photo.zoom(zoom)
                    if sub > 1:
                        photo = photo.subsample(sub)
                except tk.TclError:
                    photo = None
            if photo:
                self.photos.append(photo)
                t.image_create(mark, image=photo, pady=4)
                if href:
                    for tag in self._link_tags(href):
                        t.tag_add(tag, f"{mark}", f"{mark}+1c")
            else:
                t.insert(mark, f"[image{': ' + alt if alt else ''}]", self._link_tags(href or src))
        finally:
            t.configure(state="disabled")

    # ------------------------------------------------------------ actions
    def site_url(self) -> str:
        if self.key.startswith("gh:"):
            entry = self.app.mgr.installed.get(self.key, {})
            return f"https://github.com/{entry.get('repo') or self.key[3:]}"
        entry = self.app.mgr.installed.get(self.key, {})
        m = self.mod or {}
        return ((m.get("links") or {}).get("websiteUrl") or entry.get("url")
                or (f"https://www.curseforge.com/wow/addons/{m.get('slug') or entry.get('slug')}"
                    if (m.get("slug") or entry.get("slug")) else "https://www.curseforge.com/wow"))

    def open_site(self):
        webbrowser.open(self.site_url())

    def blocked(self) -> bool:
        entry = self.app.mgr.installed.get(self.key, {})
        return bool((self.mod or {}).get("allowModDistribution") is False or entry.get("manual"))

    def refresh(self):
        """Match the action button and file line to the addon's current state (called on every list refresh)."""
        if not self.win.winfo_exists():
            return
        app, key = self.app, self.key
        entry = app.mgr.installed.get(key) if app.mgr else None
        pend = app.pending.get(key)
        f = self.file
        latest = (f.get("displayName") or f.get("fileName")) if f else None
        have = f"Installed: {entry.get('version', '?')}." if entry else "Not installed."
        if self.release is not None:
            info, (text, on) = have, (("Update", True) if pend else ("Up to date", False))
        elif not self.mod:
            info, (text, on) = have, ("…", False)
        elif not f:
            info, (text, on) = f"{have} No file for this game version yet.", ("Not available", False)
        else:
            info = f"{have} Latest for this game version: {latest} ({str(f.get('fileDate', ''))[:10]})."
            if entry and not pend and entry.get("file_id") is not None and entry.get("file_id") >= f["id"]:
                text, on = "Up to date", False
            elif self.blocked():
                text, on = "Download on CurseForge", True
                info += ("  The author only allows downloads from CurseForge's site: download the zip there and "
                         "wowam installs it when it lands in your Downloads folder.")
            else:
                text, on = ("Update" if entry else "Install"), True
        if app.busy:
            on = False
        self.file_info.set(info)
        self.action.configure(text=text)
        self.action.state(["!disabled" if on else "disabled"])

    def do_action(self):
        app, key = self.app, self.key
        if self.release is None and self.blocked():
            if not self.file:
                return
            url = f"{self.site_url().rstrip('/')}/files/{self.file['id']}"
            webbrowser.open(url)
            if app.watch_download(key, self.name, [self.file.get("fileName")]):
                self.file_info.set(f"Waiting for {self.file.get('fileName') or 'the zip'} in "
                                   f"{app.dl_watch.folder}… (or use “Install from file…”)")
            return
        if app.busy:
            return self.file_info.set("wowam is busy with another task; try again when it has finished.")
        if key in app.mgr.installed:
            app.run_bg("Updating", lambda: app.mgr.update([key]), lambda r: app._after_update([key], result=r))
        else:
            app.run_bg("Installing", lambda: app._install_refs([key]))
        self.action.state(["disabled"])

    def copy(self):
        try:
            sel = self.text.get("sel.first", "sel.last")
        except tk.TclError:
            sel = self.text.get("1.0", "end-1c")
        self.text.clipboard_clear()
        self.text.clipboard_append(sel)


class LogView:
    """The activity log. A Canvas rather than a Text widget, so the Warcraft look can lay quest parchment
    behind the lines (a Text widget can't show an image under its text). Right-click copies the log."""
    PAD, MAX_LINES = 8, 500

    def __init__(self, parent):
        self.c = tk.Canvas(parent, height=110, highlightthickness=0, borderwidth=0)
        self.sb = ttk.Scrollbar(parent, orient="vertical", command=self.c.yview)
        self.c.configure(yscrollcommand=self.sb.set)
        self.sb.pack(side="right", fill="y")
        self.c.pack(side="left", fill="both", expand=True)
        self.lines: list = []
        self.fg, self.font, self.tile = "#000000", "TkFixedFont", None
        self.c.bind("<Configure>", lambda _e: self.relayout())
        self.c.bind("<MouseWheel>", lambda e: self.c.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        self.c.bind("<Button-4>", lambda _e: self.c.yview_scroll(-1, "units"))
        self.c.bind("<Button-5>", lambda _e: self.c.yview_scroll(1, "units"))
        self.menu = tk.Menu(self.c, tearoff=0)
        self.menu.add_command(label="Copy log", command=self.copy)
        self.c.bind("<Button-3>", lambda e: self.menu.tk_popup(e.x_root, e.y_root))

    def text(self) -> str:
        return "\n".join(self.c.itemcget(i, "text") for i in self.lines)

    def copy(self):
        self.c.clipboard_clear()
        self.c.clipboard_append(self.text())

    def _width(self):
        return max(60, self.c.winfo_width() - 2 * self.PAD)

    def _bottom(self):
        box = self.c.bbox(self.lines[-1]) if self.lines else None
        return box[3] + 2 if box else self.PAD

    def append(self, line: str):
        at_end = self.c.yview()[1] >= 0.999
        self.lines.append(self.c.create_text(self.PAD, self._bottom(), anchor="nw", text=line, width=self._width(),
                                             fill=self.fg, font=self.font))
        if len(self.lines) > self.MAX_LINES:
            self.c.delete(self.lines.pop(0))
            self.relayout()
        self._region()
        if at_end:
            self.c.yview_moveto(1.0)

    def relayout(self):
        y = self.PAD
        for i in self.lines:
            self.c.itemconfigure(i, width=self._width())
            self.c.coords(i, self.PAD, y)
            y = self.c.bbox(i)[3] + 2
        self._region()

    def _region(self):
        w, h = self.c.winfo_width(), max(self.c.winfo_height(), self._bottom() + self.PAD)
        self.c.configure(scrollregion=(0, 0, w, h))
        self.c.delete("bg")
        if self.tile:  # parchment under the whole scrollable area
            tw, th = self.tile.width(), self.tile.height()
            for x in range(0, w, tw):
                for y in range(0, h, th):
                    self.c.create_image(x, y, image=self.tile, anchor="nw", tags="bg")
            self.c.tag_lower("bg")

    def style(self, bg, fg, font, tile=None):
        self.fg, self.font, self.tile = fg, font, tile
        self.c.configure(background=bg)
        for i in self.lines:
            self.c.itemconfigure(i, fill=fg, font=font)
        self.relayout()


class Frog:
    """Easter egg: now and then a frog hops onto the status bar, sits a while, and hops off again.
    Click it and it leaps away; the frog counter (saved in the config as "frogs") goes up by one."""
    HOP, FRAMES, FRAME_MS = 30, 9, 28

    def __init__(self, app: "App", bar):
        self.app, self.bar = app, bar
        self.sit = tk.PhotoImage(master=app.root, data=wowam_art.frog().tk_data())
        self.leap = tk.PhotoImage(master=app.root, data=wowam_art.frog(leap=True).tk_data())
        self.tiny = tk.PhotoImage(master=app.root, data=wowam_art.frog(scale=1).tk_data())
        # a ttk label: in the Warcraft look it draws the stone texture under the frog's transparent pixels
        self.lbl = ttk.Label(bar, image=self.sit, padding=0, cursor="hand2")
        self.lbl.bind("<Button-1>", self.clicked)
        self.active = self.caught = False
        self.x, self.job = 0.0, None
        self.count = int(app.cfg.get("frogs") or 0)
        self.show_count()
        self.schedule(first=True)

    @staticmethod
    def wait_seconds(first=False) -> float:
        override = os.environ.get("WOWAM_FROG_SECONDS")  # for tests (and the impatient)
        if override:
            return float(override)
        return random.uniform(120, 420) if first else random.uniform(300, 1200)

    def schedule(self, first=False):
        self.job = self.app.root.after(int(self.wait_seconds(first) * 1000), self.appear)

    def restyle(self):
        self.app.frog_count.configure(image=self.tiny)

    def show_count(self):
        lbl = self.app.frog_count
        if self.count:
            lbl.configure(image=self.tiny, text=f"× {self.count}")
            if not lbl.winfo_manager():
                lbl.pack(side="right", before=self.app.status_bar.winfo_children()[0])
        else:
            lbl.pack_forget()

    def ground(self) -> int:
        return max(0, self.bar.winfo_height() - self.sit.height() - 2)

    def appear(self):
        width = self.bar.winfo_width()
        if self.active or width < 200 or not self.bar.winfo_viewable():
            return self.schedule()
        self.active, self.caught = True, False
        self.x = float(width + 2)
        self.lbl.place(x=int(self.x), y=self.ground())
        self.lbl.lift()
        self.hop_to(random.randint(int(width * 0.4), int(width * 0.8)), self.sit_a_while)

    def hop_to(self, target, then):
        if abs(target - self.x) < 4:
            return then()
        dx = max(-self.HOP, min(self.HOP, target - self.x))
        self.hop(dx, 9, lambda: self.hop_to(target, then))

    def hop(self, dx, height, then, frames=None, land=True):
        frames = frames or self.FRAMES
        start, i = self.x, [0]

        def step():
            i[0] += 1
            t = i[0] / frames
            self.x = start + dx * t
            y = self.ground() - (height * 4 * t * (1 - t) if land else height * t)
            flying = t < 1 or not land
            self.lbl.configure(image=self.leap if flying else self.sit)
            self.lbl.place(x=int(self.x), y=int(y))
            if i[0] < frames:
                self.job = self.app.root.after(self.FRAME_MS, step)
            else:
                self.job = self.app.root.after(random.randint(180, 520) if land else 1, then)
        step()

    def sit_a_while(self):
        self.job = self.app.root.after(random.randint(12_000, 30_000), self.leave)

    def leave(self):
        self.hop_to(-self.sit.width() - 4, self.gone)

    def gone(self):
        self.lbl.place_forget()
        self.lbl.configure(image=self.sit)
        self.active = False
        self.schedule()

    def clicked(self, _event=None):
        if not self.active or self.caught:
            return
        self.caught = True
        if self.job:
            self.app.root.after_cancel(self.job)
        self.count += 1
        self.app.cfg["frogs"] = self.count
        wowam.update_config_file(frogs=self.count)
        self.show_count()
        # one big leap straight up and out of sight (the status bar clips it)
        self.hop(random.choice((-12, 12)), self.ground() + self.sit.height() + 8, self.gone, frames=8, land=False)


FLAVOR_LABELS = {"forever": "WoW Forever", "retail": "Retail", "classic": "Classic Era"}


class SetupWizard:
    """First-run helper: CurseForge key -> pick your WoW install -> finish. Runs on the Tk thread;
    only the key check goes to a worker thread, and it reports back through app.ui()."""
    KEY_URL = "https://console.curseforge.com/"

    def __init__(self, app: "App"):
        self.app = app
        self.win = tk.Toplevel(app.root)
        app.style_window(self.win)
        self.win.title("Welcome to wowam")
        self.win.geometry("660x480")
        self.win.transient(app.root)
        self.win.protocol("WM_DELETE_WINDOW", self.win.destroy)
        self.key = tk.StringVar(value=app.cfg.get("api_key", ""))
        self.dir = tk.StringVar(value=app.cfg.get("addons_dir", ""))
        self.adopt = tk.BooleanVar(value=True)
        self.autocheck = tk.BooleanVar(value=app._auto_minutes() > 0)
        self.autoinstall = tk.BooleanVar(value=bool(app.cfg.get("auto_update")))
        self.shortcut = tk.BooleanVar(value=True)
        self.msg = tk.StringVar()
        self.body = ttk.Frame(self.win, padding=(20, 16, 20, 4))
        self.body.pack(fill="both", expand=True)
        nav = ttk.Frame(self.win, padding=(20, 4, 20, 14))
        nav.pack(fill="x")
        ttk.Button(nav, text="Cancel", command=self.win.destroy).pack(side="left")
        self.next_btn = ttk.Button(nav, text="Next", command=self.next)
        self.next_btn.pack(side="right")
        self.back_btn = ttk.Button(nav, text="Back", command=self.back)
        self.back_btn.pack(side="right", padx=6)
        self.page = 0
        self.show(0)

    # -- layout helpers
    def show(self, page: int):
        self.page = page
        for w in self.body.winfo_children():
            w.destroy()
        self.msg.set("")
        self.back_btn.state(["!disabled" if page else "disabled"])
        self.next_btn.configure(text="Finish" if page == 2 else "Next")
        self.next_btn.state(["!disabled"])
        [self.page_key, self.page_wow, self.page_finish][page]()

    def heading(self, text):
        ttk.Label(self.body, text=text, font=(self.app.fonts["title"].cget("family"), 14, "bold")).pack(
            anchor="w", pady=(0, 8))

    def para(self, text, **kw):
        ttk.Label(self.body, text=text, wraplength=600, justify="left", **kw).pack(anchor="w", pady=2)

    def footer_msg(self):
        ttk.Label(self.body, textvariable=self.msg, foreground=self.app.pal["error"], wraplength=600,
                  justify="left").pack(anchor="w", pady=(10, 0))

    # -- pages
    def page_key(self):
        self.heading("Step 1 of 3 — Connect to CurseForge")
        self.para("wowam downloads addons from CurseForge. That needs a free personal key, which you only "
                  "have to set up once:")
        self.para("1.  Click “Open CurseForge” and sign in (or create a free account).\n"
                  "2.  Go to “API keys”, create a key and copy it.  New keys can take a little while to be approved.\n"
                  "3.  Paste it below.")
        ttk.Button(self.body, text="Open CurseForge", command=lambda: webbrowser.open(self.KEY_URL)).pack(
            anchor="w", pady=8)
        row = ttk.Frame(self.body)
        row.pack(fill="x", pady=4)
        ent = ttk.Entry(row, textvariable=self.key, show="•")
        ent.pack(side="left", fill="x", expand=True)
        ent.focus_set()
        ent.bind("<Return>", lambda _: self.next())
        shown = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="Show", variable=shown,
                        command=lambda: ent.configure(show="" if shown.get() else "•")).pack(side="left", padx=6)
        self.para("Your key is stored only on this computer.", foreground=self.app.pal["muted"])
        self.footer_msg()

    def page_wow(self):
        self.heading("Step 2 of 3 — Find World of Warcraft")
        found = wowam.detect_addons_dirs()
        cur = self.dir.get()
        if not (cur and Path(cur).is_dir()):
            pick = next((d for d in found if "_forever_" in d.parts),
                        next((d for d in found if "_retail_" in d.parts), found[0] if found else None))
            self.dir.set(str(pick) if pick else "")
        if found:
            self.para("Pick the game version you want to manage:")
        else:
            self.para("I couldn't find World of Warcraft automatically. Click “Browse…” and choose the "
                      "AddOns folder inside your game, for example\n"
                      "World of Warcraft\\_retail_\\Interface\\AddOns   (or _forever_ for WoW Forever).")
        self.radio_frame = ttk.Frame(self.body)
        self.radio_frame.pack(fill="x", pady=6)
        for d in found:
            self._add_radio(d)
        if self.dir.get() and Path(self.dir.get()) not in found:
            self._add_radio(Path(self.dir.get()))
        ttk.Button(self.body, text="Browse…", command=self.browse).pack(anchor="w", pady=4)
        self.footer_msg()

    def _add_radio(self, d: Path):
        flavor = wowam.flavor_from_path(d)
        label = f"{FLAVOR_LABELS.get(flavor, flavor.title() if flavor else 'Other')}    ({d})"
        ttk.Radiobutton(self.radio_frame, text=label, value=str(d), variable=self.dir).pack(anchor="w", pady=2)

    def browse(self):
        d = filedialog.askdirectory(parent=self.win, title="Select your Interface/AddOns folder")
        if d:
            self.dir.set(str(Path(d)))
            self.show(1)

    def page_finish(self):
        self.heading("Step 3 of 3 — Almost done")
        self.para(f"wowam will manage:\n{self.dir.get()}")
        for var, text in [
                (self.adopt, "Include the addons I already have installed (recommended)"),
                (self.autocheck, "Check for updates automatically while wowam is open"),
                (self.autoinstall, "Also install those updates automatically"),
                (self.shortcut, "Put a shortcut on my desktop")]:
            ttk.Checkbutton(self.body, text=text, variable=var).pack(anchor="w", pady=3)
        self.para("Addons whose authors block outside downloads can still be added with “Install from file…” "
                  "after you download them from CurseForge yourself.", foreground=self.app.pal["muted"])
        self.footer_msg()

    # -- navigation
    def back(self):
        if self.page:
            self.show(self.page - 1)

    def next(self):
        if self.page == 0:
            self.check_key()
        elif self.page == 1:
            d = self.dir.get().strip()
            if not d or not Path(d).is_dir():
                self.msg.set("Pick a folder first.")
            elif Path(d).name.lower() != "addons" and not messagebox.askyesno(
                    "Are you sure?", f"“{Path(d).name}” isn't named AddOns. Use it anyway?", parent=self.win):
                pass
            else:
                self.show(2)
        else:
            self.finish()

    def check_key(self):
        key = wowam.clean_api_key(self.key.get())
        if not key:
            self.msg.set("Paste your CurseForge key first.")
            return
        self.msg.set("Checking your key…")
        self.next_btn.state(["disabled"])

        def bg():
            try:
                wowam.CurseForge(key).version_types()
                err = None
            except wowam.WowamError as e:
                err = str(e)
            self.app.ui(lambda: self.key_checked(key, err))
        threading.Thread(target=bg, daemon=True).start()

    def key_checked(self, key: str, err: str | None):
        if not self.win.winfo_exists():
            return
        if err is None:
            self.app.cfg["api_key"] = key
            self.show(1)
            return
        self.next_btn.state(["!disabled"])
        if "403" in err:
            self.msg.set("CurseForge didn't accept that key. " + (
                wowam.key_problem(key) or "It looks like a normal key, so check that you copied all of it (not "
                "your password), and that CurseForge has approved it: a brand-new key can take a while."))
        else:
            self.msg.set(f"Couldn't check the key: {err}")

    def finish(self):
        app, cfg = self.app, self.app.cfg
        cfg["addons_dir"] = self.dir.get().strip()
        cfg["flavor"] = "auto"
        cfg["auto_check_minutes"] = 60 if self.autocheck.get() else 0
        cfg["auto_update"] = bool(self.autocheck.get() and self.autoinstall.get())
        keys = ["addons_dir", "flavor", "auto_check_minutes", "auto_update"]
        if cfg.get("api_key") != os.environ.get("WOWAM_API_KEY"):  # a key from the environment stays there
            keys.append("api_key")
        try:
            wowam.set_config_values(**{k: cfg[k] for k in keys})
        except (wowam.WowamError, OSError) as e:
            return messagebox.showerror("Setup", f"Couldn't save the settings: {e}", parent=self.win)
        shortcut = self.shortcut.get()
        adopt = self.adopt.get()
        self.win.destroy()
        if not app._init_manager():
            return messagebox.showerror("Setup", app.status.get())
        if shortcut:
            try:
                app.log(f"Created shortcut: {wowam.create_shortcut()}")
            except wowam.WowamError as e:
                app.log(f"! {e}")
        app.pending.clear()
        app.refresh_list()
        if adopt:
            app.scan(then_check=True)
        else:
            app.check()


def run_gui() -> int:
    if tk is None:
        print("Tkinter isn't installed. On Bazzite/Fedora run the CLI instead, or install it "
              "in a toolbox/distrobox:  sudo dnf install python3-tkinter")
        return 1
    root = tk.Tk()
    try:
        ttk.Style().theme_use("clam")
    except tk.TclError:
        pass
    try:
        wowam.load_config()
    except wowam.WowamError as e:  # the packaged exe has no console to show this on
        aside = wowam.CONFIG_PATH.with_name("config.corrupt.json")
        if not messagebox.askyesno("wowam", f"{e}\n\nStart with fresh settings? The damaged file is kept as "
                                            f"{aside.name}, and your installed addons are not touched."):
            root.destroy()
            return 2
        try:
            os.replace(wowam.CONFIG_PATH, aside)
        except OSError as e2:
            messagebox.showerror("wowam", f"Couldn't move the damaged file aside: {e2}")
            root.destroy()
            return 2
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_gui())
