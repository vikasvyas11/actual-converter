import ctypes
from ctypes import wintypes
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import queue
import random
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from converter import (
    ALL_INPUTS, AUDIOS, IMAGES, LOSSY, PRESETS, RESIZES, ROTATIONS, VIDEOS,
    Cancelled, convert, extension, hw_summary, recommended_workers,
)

PAPER, SURFACE, SUBTLE = "#ffffff", "#fafaf9", "#f4f4f1"
INK, MUTED, LINE = "#000000", "#72726d", "#d9d9d5"
SPECTRUM = ("#ff8705", "#ff8df2", "#6385ff", "#37d7fa")
SPARKS = ("#ff8705", "#ff8df2", "#6385ff", "#37d7fa", "#fba647", "#fca6f3", "#92aeff", "#96e7f9")
BRICK_TINTS = ("#e2e0d9", "#fba647", "#fca6f3", "#92aeff", "#96e7f9")
PASTEL_BANDS = ("#fbd8b0", "#fbd0d0", "#fbcce1", "#f1cde9", "#e2cff1", "#d0d0f6", "#c6d5fa", "#c4defa", "#c2e7f9", "#c0f0f9")
FONT, MONO = "Segoe UI", "Consolas"
MODES = ("image", "video", "audio")

# 8x8 pixel swap-arrows glyph (⇄)
SWAP_CELLS = (
    (1, 5),
    (2, 1), (2, 2), (2, 3), (2, 4), (2, 5), (2, 6),
    (3, 5),
    (4, 2),
    (5, 1), (5, 2), (5, 3), (5, 4), (5, 5), (5, 6),
    (6, 2),
)


def fmt_bytes(size):
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def label(parent, text, size=10, fg=INK, bg=None, font_family=FONT, weight="normal", **kw):
    return tk.Label(parent, text=text, fg=fg, bg=bg or parent["bg"],
                    font=(font_family, size, weight), bd=0, **kw)


def button(parent, text, command, bg=SUBTLE, fg=INK, border=LINE, mono=False, **kw):
    dark = bg == INK
    px = kw.pop("padx", 10)
    py = kw.pop("pady", 5)
    return tk.Button(
        parent, text=text, command=command, bg=bg, fg=fg,
        activebackground="#262624" if dark else "#eaeae5",
        activeforeground=PAPER if dark else INK,
        disabledforeground="#8c8c88" if dark else "#9a9a94",
        relief="flat", overrelief="flat", bd=0,
        highlightthickness=1, highlightbackground=border if not dark else INK, highlightcolor=SPECTRUM[2],
        cursor="hand2", font=(MONO if mono else FONT, 9 if mono else 10, "bold"),
        padx=px, pady=py, **kw,
    )


def accept_drops(root, add):
    """Use Explorer's standard WM_DROPFILES interface; keep the callback alive with the window."""
    user32, shell = ctypes.windll.user32, ctypes.windll.shell32
    hwnd = root.winfo_id()
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    hwnd = user32.GetParent(hwnd) or hwnd
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    setter = user32.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user32.SetWindowLongW
    setter.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
    setter.restype = ctypes.c_void_p
    user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.CallWindowProcW.restype = ctypes.c_ssize_t
    shell.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
    shell.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell.DragFinish.argtypes = [wintypes.HANDLE]

    @callback_type
    def dispatch(window, message, wp, lp):
        if message == 0x0233:
            paths = []
            try:
                for idx in range(shell.DragQueryFileW(wp, 0xffffffff, None, 0)):
                    size = shell.DragQueryFileW(wp, idx, None, 0) + 1
                    buf = ctypes.create_unicode_buffer(size)
                    shell.DragQueryFileW(wp, idx, buf, size)
                    paths.append(buf.value)
            finally:
                shell.DragFinish(wp)
            root.after_idle(add, paths)
            return 0
        return user32.CallWindowProcW(previous, window, message, wp, lp)

    previous = setter(hwnd, -4, ctypes.cast(dispatch, ctypes.c_void_p))
    if not previous:
        return
    shell.DragAcceptFiles(hwnd, True)
    root._drop_callback = dispatch


class Desk:
    def __init__(self, root):
        self.root = root
        self.scale = min(float(root.tk.call("tk", "scaling")) * .75,
                         (root.winfo_screenwidth() - 40) / 960, (root.winfo_screenheight() - 90) / 700)
        root.tk.call("tk", "scaling", self.scale * 4 / 3)
        px = lambda value: round(value * self.scale)
        self.px = px
        self.jobs = {}
        self.events = queue.Queue()
        self.cancel = None
        self.closing = False
        self.directory = None
        self.last = None
        self.current_mode = "image"
        self.strip_var = tk.BooleanVar(value=False)
        self.hw_var = tk.BooleanVar(value=True)
        self._logo_sparks = []
        self._logo_pointer = None
        self._logo_after = None
        self._logo_last = 0.0
        self._logo_phase = 0
        self._hero_cells = {}
        self._hero_after = None
        self._hero_bucket = None
        self._hero_size = (0, 0)

        root.title("actual converter")
        root.iconbitmap(str(Path(__file__).with_name("actual.ico")))
        root.configure(bg=PAPER)
        width = min(px(1060), root.winfo_screenwidth() - 40)
        height = min(px(720), root.winfo_screenheight() - 90)
        x = max(0, (root.winfo_screenwidth() - width) // 2)
        y = max(0, (root.winfo_screenheight() - height - 60) // 2)
        root.geometry(f"{width}x{height}+{x}+{y}")
        root.minsize(px(800), px(640))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Treeview", background=PAPER, fieldbackground=PAPER, foreground=INK,
                        borderwidth=0, rowheight=px(30), font=(FONT, 9))
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.map("Treeview", background=[("selected", "#edf1ff")], foreground=[("selected", INK)])
        style.configure("TCombobox", padding=5, fieldbackground=PAPER, bordercolor=LINE, arrowsize=13)
        style.map("TCombobox", fieldbackground=[("readonly", PAPER)])

        header = tk.Frame(root, bg=PAPER, padx=24, pady=8)
        header.grid(row=0, column=0, sticky="ew")
        self.logo_canvas = tk.Canvas(header, bg=PAPER, width=px(300), height=px(40),
                                     highlightthickness=0, cursor="hand2")
        self.logo_canvas.pack(side="left")
        self.logo_canvas.bind("<Motion>", self._on_logo_motion)
        self.logo_canvas.bind("<Leave>", self._on_logo_leave)
        self._draw_logo()

        tk.Label(header, text="WINDOWS  ·  TURBO", bg=INK, fg=PAPER,
                 font=(MONO, 9, "bold"), padx=9, pady=4).pack(side="right")
        self.engine_badge = tk.Label(header, text=f"{os.cpu_count() or 4} CORES", bg=SUBTLE, fg=MUTED,
                                     font=(MONO, 8, "bold"), padx=8, pady=4)
        self.engine_badge.pack(side="right", padx=(0, 8))
        tk.Frame(root, bg=LINE, height=1).grid(row=1, column=0, sticky="ew")

        body = tk.Frame(root, bg=PAPER, padx=24, pady=12)
        body.grid(row=2, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        top_row = tk.Frame(body, bg=PAPER)
        top_row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        tk.Label(top_row, text="Conversion desk", font=("Georgia", 25), bg=PAPER, fg=INK).pack(side="left")
        tk.Label(top_row, text="IMAGE · VIDEO · AUDIO · FOLDERS · OFFLINE", font=(MONO, 8, "bold"),
                 bg=SUBTLE, fg=MUTED, padx=8, pady=4).pack(side="right", pady=5)

        left = tk.Frame(body, bg=PAPER)
        left.grid(row=1, column=0, sticky="nsew", padx=(0, 14))
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=3)
        left.rowconfigure(1, weight=2)

        self.hero = tk.Canvas(left, bg=SURFACE, height=px(176), width=px(280),
                              highlightthickness=1, highlightbackground=LINE, cursor="hand2")
        self.hero.grid(row=0, column=0, sticky="nsew", pady=(0, 12))
        self.hero.bind("<Configure>", self.draw_hero)
        self.hero.bind("<Motion>", self._on_hero_motion)
        self.hero.bind("<Leave>", self._on_hero_leave)
        self.hero.bind("<Button-1>", lambda e: self.browse())
        self.browse_button = button(self.hero, "+  CHOOSE FILES", self.browse, bg=INK, fg=PAPER, mono=True)

        box = tk.Frame(left, bg=PAPER, highlightbackground=LINE, highlightthickness=1, padx=14, pady=10)
        box.grid(row=1, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(1, weight=1)
        qhead = tk.Frame(box, bg=PAPER)
        qhead.grid(sticky="ew")
        self.count = label(qhead, "FILE QUEUE  ·  0", 9, font_family=MONO, weight="bold")
        self.count.pack(side="left")
        self.clear = button(qhead, "CLEAR", self.clear_queue, bg=PAPER, mono=True)
        self.clear.pack(side="right")
        rows = tk.Frame(box, bg=PAPER)
        rows.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        self.tree = ttk.Treeview(rows, columns=("type", "name", "size", "status"), show="tree", height=3, selectmode="extended")
        self.tree.column("#0", width=0, stretch=False)
        self.tree.column("type", width=px(52), minwidth=36, stretch=False)
        self.tree.column("name", width=px(160), minwidth=60, stretch=True)
        self.tree.column("size", width=px(120), minwidth=64, stretch=False)
        self.tree.column("status", width=px(90), minwidth=56, stretch=False)
        scroll = ttk.Scrollbar(rows, orient="vertical", command=self.tree.yview)

        def scroll_range(first, last):
            scroll.set(first, last)
            if float(first) > 0 or float(last) < 1:
                scroll.pack(side="right", fill="y", before=self.tree)
            else:
                scroll.pack_forget()

        self.tree.configure(yscrollcommand=scroll_range)
        self.tree.pack(fill="both", expand=True)
        self.empty = label(rows, "Drop files or folders here — images, videos, or audio.", fg=MUTED)
        self.tree.bind("<Double-1>", self.inspect_row)
        self.tree.bind("<Return>", self.inspect_row)
        self.tree.bind("<Delete>", lambda e: self.remove(self.tree.selection()))

        settings = tk.Frame(body, bg=SURFACE, width=px(304), highlightbackground=LINE, highlightthickness=1)
        settings.grid(row=1, column=1, sticky="nsew")
        settings.grid_propagate(False)
        settings.columnconfigure(0, weight=1)
        settings.rowconfigure(0, weight=1)
        fields = tk.Frame(settings, bg=SURFACE, padx=16, pady=12)
        fields.grid(sticky="nsew")
        label(fields, "OUTPUT", 8, fg=MUTED, font_family=MONO, weight="bold").pack(anchor="w")
        tk.Label(fields, text="Output settings", bg=SURFACE, fg=INK, font=("Georgia", 17)).pack(anchor="w", pady=(1, 8))

        modes = tk.Frame(fields, bg=LINE, padx=1, pady=1)
        modes.pack(fill="x")
        self.tabs = {}
        for m in MODES:
            tab = button(modes, m.upper(), lambda val=m: self.mode(val), mono=True, padx=6)
            tab.pack(side="left", fill="x", expand=True)
            self.tabs[m] = tab
        ramp = tk.Canvas(fields, bg=SURFACE, height=2, highlightthickness=0)
        ramp.pack(fill="x", pady=(0, 2))
        ramp.bind("<Configure>", lambda e, c=ramp: self._draw_ramp(c, e.width, e.height))

        self.fmt = self.combo(fields, "FORMAT")
        self.preset = self.combo(fields, "PRESET")
        self.fmt.bind("<<ComboboxSelected>>", lambda e: self.presets())
        self.preset.bind("<<ComboboxSelected>>", lambda e: self.hint())

        xform = tk.Frame(fields, bg=SURFACE)
        xform.pack(fill="x", pady=(8, 0))
        xform.columnconfigure(0, weight=1)
        xform.columnconfigure(1, weight=1)
        left_xf = tk.Frame(xform, bg=SURFACE)
        left_xf.grid(row=0, column=0, sticky="ew", padx=(0, 5))
        label(left_xf, "RESIZE", 8, font_family=MONO, weight="bold").pack(anchor="w", pady=(0, 2))
        self.resize = ttk.Combobox(left_xf, state="readonly", values=list(RESIZES.keys()), font=(FONT, 9), width=11)
        self.resize.set("Original")
        self.resize.pack(fill="x")
        right_xf = tk.Frame(xform, bg=SURFACE)
        right_xf.grid(row=0, column=1, sticky="ew", padx=(5, 0))
        label(right_xf, "ROTATE", 8, font_family=MONO, weight="bold").pack(anchor="w", pady=(0, 2))
        self.rotate = ttk.Combobox(right_xf, state="readonly", values=list(ROTATIONS.keys()), font=(FONT, 9), width=10)
        self.rotate.set("None")
        self.rotate.pack(fill="x")

        opts = tk.Frame(fields, bg=SURFACE)
        opts.pack(fill="x", pady=(8, 0))
        self.strip_chk = tk.Checkbutton(opts, text="Strip metadata", variable=self.strip_var,
                                        bg=SURFACE, fg=INK, activebackground=SURFACE, selectcolor=PAPER,
                                        font=(FONT, 9), bd=0, highlightthickness=0, cursor="hand2")
        self.strip_chk.pack(side="left")
        self.hw_chk = tk.Checkbutton(opts, text="GPU accel", variable=self.hw_var,
                                     bg=SURFACE, fg=INK, activebackground=SURFACE, selectcolor=PAPER,
                                     font=(FONT, 9), bd=0, highlightthickness=0, cursor="hand2")
        self.hw_chk.pack(side="right")

        label(fields, "SAVE TO", 8, font_family=MONO, weight="bold").pack(anchor="w", pady=(8, 2))
        dest = tk.Frame(fields, bg=SURFACE)
        dest.pack(fill="x")
        self.change = button(dest, "CHANGE", self.choose_folder, bg=PAPER, mono=True, pady=4)
        self.change.pack(side="right")
        self.folder_name = label(dest, "Next to original", 9, fg=MUTED, anchor="w")
        self.folder_name.pack(side="left", fill="x", expand=True)
        self.reset = button(fields, "Use original folder", lambda: self.set_folder(None), bg=PAPER, pady=3)
        self.note = label(fields, "", 8, fg=MUTED, justify="left", wraplength=px(266))
        self.note.pack(anchor="w", pady=(7, 0))
        self.action = button(settings, "CONVERT FILES  →", self.start, bg=INK, fg=PAPER, mono=True)
        self.action.grid(row=1, column=0, sticky="ew", padx=16, pady=(3, 12), ipady=4)

        tk.Frame(root, bg=LINE, height=1).grid(row=3, column=0, sticky="ew")
        footer = tk.Frame(root, bg=SUBTLE, padx=24, pady=6)
        footer.grid(row=4, column=0, sticky="ew")
        self.dot = label(footer, "■", 8, fg=SPECTRUM[2], font_family=MONO)
        self.dot.pack(side="left")
        self.status = label(footer, "Ready", 9, font_family=MONO, anchor="w")
        self.status.pack(side="left", padx=8, fill="x", expand=True)
        self.reveal = button(footer, "SHOW OUTPUT", self.show_output, bg=PAPER, mono=True)
        self.mode("image")
        self.refresh()
        root.bind("<Control-o>", lambda e: self.browse())
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.update_idletasks()
        accept_drops(root, self.add)
        # Probe Pillow/GPU asynchronously so window opens instantaneously.
        root.after(120, self._start_probe)

    def _start_probe(self):
        def run_probe():
            text = hw_summary()
            if not self.closing:
                try:
                    self.root.after(0, lambda t=text: self._set_badge(t))
                except tk.TclError:
                    pass
        threading.Thread(target=run_probe, daemon=True).start()

    def _set_badge(self, text):
        if not self.closing:
            try:
                self.engine_badge.configure(text=text)
            except tk.TclError:
                pass

    @staticmethod
    def combo(parent, title):
        label(parent, title, 8, font_family=MONO, weight="bold").pack(anchor="w", pady=(8, 2))
        combo = ttk.Combobox(parent, state="readonly", font=(FONT, 10), width=16)
        combo.pack(fill="x")
        return combo

    @staticmethod
    def _draw_ramp(canvas, width, height):
        canvas.delete("all")
        if width <= 0:
            return
        seg = width / len(SPECTRUM)
        for i, color in enumerate(SPECTRUM):
            canvas.create_rectangle(round(i * seg), 0, round((i + 1) * seg) + 1, height, fill=color, outline="")

    def _draw_logo(self):
        if self.closing:
            return
        c = self.logo_canvas
        try:
            c.delete("all")
        except tk.TclError:
            return
        now = time.monotonic()
        self._logo_sparks = [s for s in self._logo_sparks if s[5] > now]
        for x, y, w, h, color, _ in self._logo_sparks:
            c.create_rectangle(x, y, x + w, y + h, fill=color, outline="")

        size = max(24, self.px(32))
        x0, y0 = self.px(4), self.px(4)
        c.create_rectangle(x0, y0, x0 + size, y0 + size, fill=INK, outline="")
        cell = size / 10.0
        pad = size / 10.0
        active = self._logo_pointer is not None
        for r, col in SWAP_CELLS:
            dx = dy = 0
            color = SPECTRUM[min(3, (col * 4) // 8)]
            if active:
                px_x = x0 + pad + col * cell + cell / 2
                px_y = y0 + pad + r * cell + cell / 2
                dist = ((px_x - self._logo_pointer[0]) ** 2 + (px_y - self._logo_pointer[1]) ** 2) ** 0.5
                if dist < size * 1.1:
                    color = SPECTRUM[(col + self._logo_phase) % len(SPECTRUM)]
                    if dist < size * 0.55 and ((col + r + self._logo_phase) % 5 == 0):
                        dx = 0.75 if r < 4 else -0.75
                        dy = -0.5 if (col % 2 == 0) else 0.5
            rx = x0 + pad + (col + dx) * cell
            ry = y0 + pad + (r + dy) * cell
            c.create_rectangle(rx, ry, rx + cell - 0.5, ry + cell - 0.5, fill=color, outline="")

        c.create_text(x0 + size + self.px(11), y0 + size / 2, text="actual converter",
                      anchor="w", fill=INK, font=(FONT, 15, "bold"))

    def _on_logo_motion(self, event):
        self._logo_pointer = (event.x, event.y)
        now = time.monotonic()
        if now - self._logo_last >= 0.04:
            self._logo_last = now
            self._logo_phase = (self._logo_phase + 1) % 100
            for _ in range(2):
                if len(self._logo_sparks) >= 20:
                    self._logo_sparks.pop(0)
                sx = round((event.x + random.randint(-14, 14)) / 4) * 4
                sy = round((event.y + random.randint(-10, 10)) / 4) * 4
                wide = random.random() > 0.35
                self._logo_sparks.append((
                    sx, sy, 6 if wide else 4, 3 if wide else 4,
                    random.choice(SPARKS) if random.random() > 0.15 else INK,
                    now + random.uniform(0.18, 0.34),
                ))
        self._draw_logo()
        if self._logo_after is None:
            self._logo_after = self.root.after(45, self._tick_logo)

    def _on_logo_leave(self, _event):
        self._logo_pointer = None
        if self._logo_after is None and self._logo_sparks:
            self._logo_after = self.root.after(45, self._tick_logo)
        else:
            self._draw_logo()

    def _tick_logo(self):
        self._logo_after = None
        if self.closing:
            return
        self._draw_logo()
        if self._logo_pointer is not None or self._logo_sparks:
            self._logo_after = self.root.after(45, self._tick_logo)

    def draw_hero(self, event):
        c = self.hero
        c.delete("all")
        w, h = event.width, event.height
        self._hero_size = (w, h)
        factor = self.scale
        bw = max(28, round(56 * factor))
        bh = max(14, round(28 * factor))
        for row, y in enumerate(range(0, h + bh, bh)):
            c.create_line(0, y, w, y, fill="#eaeae5")
            offset = (bw // 2) if (row % 2) else 0
            for x in range(offset, w + bw, bw):
                c.create_line(x, y, x, min(h, y + bh), fill="#eaeae5")

        pad_x = max(12, round(18 * factor))
        pad_y = max(10, round(14 * factor))
        px1, py1 = pad_x, pad_y
        px2, py2 = max(px1 + 80, w - pad_x), max(py1 + 80, h - pad_y)
        pw, ph = px2 - px1, py2 - py1

        band_h = ph / len(PASTEL_BANDS)
        for i, color in enumerate(PASTEL_BANDS):
            by1 = py1 + round(i * band_h)
            by2 = py1 + round((i + 1) * band_h)
            c.create_rectangle(px1, by1, px2, by2, fill=color, outline="", tags="plate")
        c.create_rectangle(px1, py1, px2, py2, outline=LINE, width=1, tags="plate")

        seg_w = pw / len(SPECTRUM)
        for i, color in enumerate(SPECTRUM):
            c.create_rectangle(px1 + round(i * seg_w), py2 - 2,
                               px1 + round((i + 1) * seg_w), py2,
                               fill=color, outline="", tags="plate")

        cx = (px1 + px2) / 2
        button_h = self.browse_button.winfo_reqheight()
        button_y = py2 - max(14, round(16 * factor)) - button_h / 2
        title_y = button_y - button_h / 2 - max(16, round(18 * factor))
        cards_y = (py1 + title_y) / 2 - 4 * factor

        cw = max(48, round(60 * factor))
        ch = max(26, round(32 * factor))
        gap = max(14, round(18 * factor))
        c.create_rectangle(cx - gap - cw, cards_y - ch / 2, cx - gap, cards_y + ch / 2,
                           fill=PAPER, outline=INK, width=1, tags="plate")
        c.create_text(cx - gap - cw / 2, cards_y, text="HEIC", fill=INK,
                      font=(MONO, max(9, round(10 * factor)), "bold"), tags="plate")
        c.create_text(cx, cards_y, text="→", fill=INK, font=(MONO, max(10, round(12 * factor))), tags="plate")
        c.create_rectangle(cx + gap, cards_y - ch / 2, cx + gap + cw, cards_y + ch / 2,
                           fill=INK, outline=INK, width=1, tags="plate")
        c.create_text(cx + gap + cw / 2, cards_y, text="JPG", fill=PAPER,
                      font=(MONO, max(9, round(10 * factor)), "bold"), tags="plate")

        c.create_text(cx, title_y, text="Drop files or folders here", fill=INK,
                      font=("Georgia", max(13, round(16 * factor))), tags="plate")
        c.create_window(cx, button_y, window=self.browse_button, tags="plate")
        self._draw_hero_trail()

    def _draw_hero_trail(self):
        if self.closing:
            return
        c = self.hero
        try:
            c.delete("trail")
        except tk.TclError:
            return
        now = time.monotonic()
        self._hero_cells = {k: v for k, v in self._hero_cells.items() if v[1] > now}
        cw = max(14, round(28 * self.scale))
        ch = max(7, round(14 * self.scale))
        for (col, row), (color, _) in self._hero_cells.items():
            x0, y0 = col * cw + 1, row * ch + 1
            c.create_rectangle(x0, y0, x0 + cw - 1, y0 + ch - 1, fill=color, outline="", tags="trail")
        if self._hero_cells and c.find_withtag("plate"):
            c.tag_lower("trail", "plate")

    def _on_hero_motion(self, event):
        cw = max(14, round(28 * self.scale))
        ch = max(7, round(14 * self.scale))
        col, row = event.x // cw, event.y // ch
        bucket = (col >> 1, row >> 1)
        if bucket == self._hero_bucket:
            return
        self._hero_bucket = bucket
        now = time.monotonic()
        for dc, dr in ((0, 0), (random.choice((-1, 1)), 0), (0, random.choice((-1, 1)))):
            key = (max(0, col + dc), max(0, row + dr))
            if len(self._hero_cells) >= 16 and key not in self._hero_cells:
                self._hero_cells.pop(next(iter(self._hero_cells)))
            self._hero_cells[key] = (random.choice(BRICK_TINTS), now + random.uniform(0.45, 0.85))
        self._draw_hero_trail()
        if self._hero_after is None:
            self._hero_after = self.root.after(60, self._tick_hero)

    def _on_hero_leave(self, _event):
        self._hero_bucket = None

    def _tick_hero(self):
        self._hero_after = None
        if self.closing:
            return
        self._draw_hero_trail()
        if self._hero_cells:
            self._hero_after = self.root.after(60, self._tick_hero)

    def mode(self, target):
        if isinstance(target, bool):
            target = "video" if target else "image"
        self.current_mode = target
        for name, tab in self.tabs.items():
            active = name == target
            tab.configure(bg=INK if active else SUBTLE, fg=PAPER if active else MUTED,
                          highlightbackground=INK if active else LINE)
        options = {"image": IMAGES, "video": VIDEOS, "audio": AUDIOS}[target]
        self.fmt.configure(values=options)
        self.fmt.set(options[0])
        is_audio = target == "audio"
        self.resize.configure(state="disabled" if is_audio else "readonly")
        self.rotate.configure(state="disabled" if is_audio else "readonly")
        self.hw_chk.configure(state="normal" if target == "video" else "disabled")
        self.presets()

    def presets(self):
        fmt = self.fmt.get()
        if self.current_mode == "image":
            adjustable = fmt in LOSSY or fmt in {"PNG", "TIFF"}
            options = list(PRESETS) if adjustable else ["Standard"]
        elif self.current_mode == "video":
            adjustable = fmt != "GIF"
            options = [*PRESETS, "Copy streams"] if adjustable else ["Turbo", "Balanced"]
        else:
            adjustable = fmt not in {"WAV", "AIFF"}
            options = [*PRESETS, "Copy streams"] if adjustable else ["Standard", "Copy streams"]
        self.preset.configure(values=options, state="readonly" if len(options) > 1 else "disabled")
        if self.preset.get() not in options:
            self.preset.set("Balanced" if "Balanced" in options else options[0])
        self.hint()

    def hint(self):
        preset = self.preset.get()
        fmt = self.fmt.get()
        if preset == "Copy streams":
            msg = "Instant remux — zero re-encoding, original quality."
        elif self.current_mode == "audio":
            msg = "Extracts audio from video or converts audio files."
        elif self.current_mode == "image":
            msg = "Native C multi-core engine. Videos use first frame."
        elif fmt == "GIF":
            msg = "Fast looping animation · 12 fps · up to 720 px."
        else:
            msg = "Still images become 5s clips. Turbo uses fastest codec."
        self.note.configure(text=msg)

    def browse(self):
        if self.cancel is not None:
            return
        patterns = " ".join("*." + f.lower() for f in sorted(ALL_INPUTS))
        paths = filedialog.askopenfilenames(
            parent=self.root, title="Add images, videos, or audio",
            filetypes=[("Supported media", patterns), ("All files", "*.*")],
        )
        if paths:
            self.add(paths)

    def add(self, paths):
        if self.cancel is not None:
            return
        skipped = 0
        candidates = []
        for value in paths:
            p = Path(value).resolve()
            if p.is_dir():
                for child in sorted(p.rglob("*")):
                    if child.is_file():
                        candidates.append(child)
            else:
                candidates.append(p)
        for path in candidates:
            if not path.is_file() or extension(path) not in ALL_INPUTS:
                skipped += 1
                continue
            key = str(path).casefold()
            if key in self.jobs:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                skipped += 1
                continue
            self.jobs[key] = {"path": path, "size": size, "out": None, "error": None}
            self.tree.insert("", "end", iid=key, values=(extension(path), path.name, fmt_bytes(size), "Ready"))
        self.refresh()
        self.status.configure(text=f"{len(self.jobs)} in queue" + (f"  ·  {skipped} unsupported/missing" if skipped else ""))

    def refresh(self):
        self.count.configure(text=f"FILE QUEUE  ·  {len(self.jobs)}")
        self.action.configure(state="normal" if self.jobs else "disabled")
        self.clear.configure(state="normal" if self.jobs and self.cancel is None else "disabled")
        if self.jobs:
            self.empty.place_forget()
        else:
            self.empty.place(relx=.5, rely=.5, anchor="center")

    def remove(self, keys):
        if self.cancel is not None:
            return
        for key in list(keys):
            self.tree.delete(key)
            del self.jobs[key]
        self.refresh()
        self.status.configure(text="Ready")

    def clear_queue(self):
        self.remove(self.jobs.keys())

    def choose_folder(self):
        folder = filedialog.askdirectory(parent=self.root, title="Choose an output folder", initialdir=self.directory)
        if folder:
            self.set_folder(Path(folder))

    def set_folder(self, value):
        self.directory = value
        self.folder_name.configure(text=(value.name or str(value)) if value else "Next to original")
        if value:
            self.reset.pack(before=self.note, anchor="w", pady=(3, 0))
        else:
            self.reset.pack_forget()

    def inspect_row(self, event):
        key = self.tree.identify_row(event.y) if event.type == tk.EventType.ButtonPress else self.tree.focus()
        if key in self.jobs:
            job = self.jobs[key]
            if job["error"]:
                messagebox.showerror(job["path"].name, job["error"], parent=self.root)
            elif job["out"]:
                self.show_output(job["out"])

    def show_output(self, path=None):
        path = path or self.last
        if path and path.is_file():
            subprocess.Popen(f'explorer.exe /select,"{path}"')
        else:
            self.status.configure(text="This output has been moved or deleted.")

    def start(self):
        if self.cancel is not None:
            self.cancel.set()
            self.status.configure(text="Cancelling…")
            return
        if not self.jobs:
            return
        fmt = self.fmt.get()
        preset = self.preset.get()
        mode = self.current_mode
        resize = self.resize.get() if mode != "audio" else None
        rotate = self.rotate.get() if mode != "audio" else None
        strip_meta = self.strip_var.get()
        hw_accel = self.hw_var.get()
        folder = self.directory
        workers = recommended_workers(len(self.jobs), mode)

        self.cancel = stop = threading.Event()
        for widget in [self.browse_button, self.clear, self.change, self.reset, self.fmt, self.preset,
                       self.resize, self.rotate, self.strip_chk, self.hw_chk, *self.tabs.values()]:
            widget.configure(state="disabled")
        self.action.configure(text="CANCEL CONVERSION")
        self.dot.configure(fg=SPECTRUM[0])
        self.reveal.pack_forget()
        self.last = None
        self.finished = self.failed = self.cancelled = 0
        self.started = time.monotonic()
        self.status.configure(text=f"Converting {len(self.jobs)} file(s) with {workers} worker(s)…")
        for key, job in self.jobs.items():
            job.update(out=None, error=None)
            self.tree.set(key, "size", fmt_bytes(job["size"]))
            self.tree.set(key, "status", "Waiting")

        def worker(item):
            key, job = item
            try:
                if stop.is_set():
                    raise Cancelled()
                self.events.put((key, "Running", None))
                output = convert(
                    job["path"], folder or job["path"].parent, fmt, mode == "video", preset, stop,
                    lambda p: self.events.put((key, f"{p}%", None)),
                    mode=mode, resize=resize, rotate=rotate, strip_meta=strip_meta, hw_accel=hw_accel,
                )
                self.events.put((key, "Saved", output))
            except Cancelled:
                self.events.put((key, "Cancelled", None))
            except Exception as exc:
                self.events.put((key, "Failed", str(exc)))

        def batch():
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(worker, self.jobs.items()))
            self.events.put((None, "Done", None))

        threading.Thread(target=batch, daemon=True).start()
        self.root.after(25, self.poll)

    def poll(self):
        while not self.events.empty():
            key, status, data = self.events.get_nowait()
            if key is None:
                elapsed = max(0.001, time.monotonic() - self.started)
                rate = self.finished / elapsed
                msg = f"{self.finished} saved in {elapsed:.2f} s ({rate:.1f}/s)"
                if self.failed:
                    msg += f"  ·  {self.failed} failed (double-click)"
                if self.cancelled:
                    msg += f"  ·  {self.cancelled} cancelled"
                self.status.configure(text=msg)
                self.dot.configure(fg=INK if not self.failed else SPECTRUM[0])
                self.cancel = None
                for widget in [self.browse_button, self.clear, self.change, self.reset,
                               self.strip_chk, *self.tabs.values()]:
                    widget.configure(state="normal")
                self.fmt.configure(state="readonly")
                if self.current_mode != "audio":
                    self.resize.configure(state="readonly")
                    self.rotate.configure(state="readonly")
                if self.current_mode == "video":
                    self.hw_chk.configure(state="normal")
                self.presets()
                self.action.configure(text="CONVERT FILES  →")
                if self.last:
                    self.reveal.pack(side="right")
                if self.closing:
                    self.root.destroy()
                return
            self.tree.set(key, "status", status)
            if status == "Saved":
                self.jobs[key]["out"] = self.last = data
                try:
                    out_size = data.stat().st_size
                    in_size = self.jobs[key]["size"]
                    pct = round((out_size - in_size) * 100 / in_size) if in_size > 0 else 0
                    sign = "+" if pct > 0 else ""
                    self.tree.set(key, "size", f"{fmt_bytes(out_size)} ({sign}{pct}%)")
                except OSError:
                    pass
                self.finished += 1
                self.status.configure(text=f"{self.finished} of {len(self.jobs)} saved")
            elif status == "Failed":
                self.jobs[key]["error"] = data
                self.failed += 1
            elif status == "Cancelled":
                self.cancelled += 1
        self.root.after(30, self.poll)

    def close(self):
        self.closing = True
        if self.cancel is None:
            self.root.destroy()
        else:
            self.cancel.set()
            self.status.configure(text="Finishing cancellation…")


if __name__ == "__main__":
    import sys
    ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    desk = Desk(root)
    if sys.argv[1:]:
        desk.add(sys.argv[1:])
    root.mainloop()
