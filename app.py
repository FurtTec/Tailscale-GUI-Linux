#!/usr/bin/env python3
"""Desktop GUI for common Tailscale tasks on Linux.

This app wraps the `tailscale` CLI. It requires the Tailscale daemon to be
installed and running.
"""

from __future__ import annotations

import json
import queue
import shlex
import subprocess
import threading
import time
import tkinter as tk
import shutil
import sys
import os
import fcntl
from pathlib import Path
from dataclasses import dataclass
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from typing import Any

GTK_TRAY_SUPPORTED = False
Gtk = None
GLib = None
AppIndicator3 = None

try:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator3
    from gi.repository import GLib, Gtk

    GTK_TRAY_SUPPORTED = True
except Exception:
    GTK_TRAY_SUPPORTED = False

# Pillow is imported independently of pystray: the GTK AppIndicator backend
# needs PIL to draw the icon and its badges but has no use for pystray, so the
# two must not share a failure path.
try:
    from PIL import Image, ImageDraw

    PIL_SUPPORTED = True
except Exception:
    Image = None
    ImageDraw = None
    PIL_SUPPORTED = False

try:
    import pystray

    TRAY_SUPPORTED = True
    TRAY_IMPORT_ERROR = ""
except Exception:
    pystray = None
    TRAY_SUPPORTED = False
    TRAY_IMPORT_ERROR = "pystray is not installed"

if TRAY_SUPPORTED and not PIL_SUPPORTED:
    # pystray cannot build an icon image without Pillow.
    TRAY_SUPPORTED = False
    TRAY_IMPORT_ERROR = "Pillow is not installed"


# ---------------------------------------------------------------------------
# Design tokens
#
# The palette stays black and white, but avoids pure #000/#fff: softened
# near-black/near-white plus grey borders read as deliberate rather than
# unstyled. Green/red appear only as state signals (tray badge, status dot).
# ---------------------------------------------------------------------------

COLOR_BG = "#0a0a0a"
COLOR_SURFACE = "#141414"
COLOR_HOVER = "#1f1f1f"
COLOR_TEXT = "#f2f2f2"
COLOR_TEXT_MUTED = "#9a9a9a"
COLOR_TEXT_DISABLED = "#5c5c5c"
COLOR_BORDER = "#2a2a2a"
COLOR_BORDER_STRONG = "#3d3d3d"
COLOR_ROW_ALT = "#161616"
COLOR_SUCCESS = "#3fb950"
COLOR_ERROR = "#f04747"

# Spacing scale. Use these instead of ad-hoc pixel values.
PAD_XS = 4
PAD_SM = 8
PAD_MD = 12
PAD_LG = 16

# Font families are resolved at runtime against what the distro actually has.
FONT_STACK_UI = ("Inter", "Cantarell", "Ubuntu", "DejaVu Sans", "Helvetica")
FONT_STACK_MONO = ("JetBrains Mono", "Fira Mono", "Ubuntu Mono", "DejaVu Sans Mono", "Courier")

# Tray/window icon geometry, expressed in the logo's native 256x256 space.
LOGO_NODE_OFFSET = 40
LOGO_HUB_RADIUS = 22
LOGO_NODE_RADIUS = 15
LOGO_SPOKE_WIDTH = 9


@dataclass
class CommandResult:
    ok: bool
    command: list[str]
    stdout: str
    stderr: str
    returncode: int


class TailscaleCLI:
    """Small helper around the tailscale command."""

    binary = "tailscale"

    @staticmethod
    def _looks_like_permission_error(result: CommandResult) -> bool:
        text = f"{result.stderr}\n{result.stdout}".lower()
        permission_markers = [
            "access denied",
            "checkprefs access denied",
            "permission denied",
            "use 'sudo tailscale",
        ]
        return any(marker in text for marker in permission_markers)

    @staticmethod
    def _needs_privileges(args: list[str]) -> bool:
        if not args:
            return False
        privileged = {"up", "down", "set", "login", "logout", "switch", "funnel", "serve"}
        return args[0] in privileged

    @classmethod
    def run(cls, args: list[str], timeout: int = 30) -> CommandResult:
        cmd = [cls.binary, *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return CommandResult(
                ok=proc.returncode == 0,
                command=cmd,
                stdout=proc.stdout.strip(),
                stderr=proc.stderr.strip(),
                returncode=proc.returncode,
            )
        except FileNotFoundError:
            return CommandResult(
                ok=False,
                command=cmd,
                stdout="",
                stderr="tailscale binary not found in PATH.",
                returncode=127,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(
                ok=False,
                command=cmd,
                stdout="",
                stderr=f"Command timed out after {timeout} seconds.",
                returncode=124,
            )

    @classmethod
    def run_with_privilege_fallback(cls, args: list[str], timeout: int = 30) -> CommandResult:
        result = cls.run(args, timeout=timeout)

        if result.ok:
            return result

        if not cls._needs_privileges(args):
            return result

        if not cls._looks_like_permission_error(result):
            return result

        pkexec_path = shutil.which("pkexec")
        if not pkexec_path:
            return result

        pkexec_cmd = [pkexec_path, cls.binary, *args]
        try:
            proc = subprocess.run(
                pkexec_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return CommandResult(
                ok=proc.returncode == 0,
                command=pkexec_cmd,
                stdout=proc.stdout.strip(),
                stderr=proc.stderr.strip(),
                returncode=proc.returncode,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(
                ok=False,
                command=pkexec_cmd,
                stdout="",
                stderr=f"Privileged command timed out after {timeout} seconds.",
                returncode=124,
            )

    @classmethod
    def status_json(cls) -> tuple[dict[str, Any] | None, CommandResult]:
        result = cls.run(["status", "--json"])
        if not result.ok:
            return None, result
        try:
            return json.loads(result.stdout), result
        except json.JSONDecodeError as exc:
            parse_error = CommandResult(
                ok=False,
                command=result.command,
                stdout=result.stdout,
                stderr=f"Failed to parse JSON: {exc}",
                returncode=1,
            )
            return None, parse_error


class App(tk.Tk):
    def __init__(self, start_minimized: bool = False) -> None:
        super().__init__()
        self.base_dir = Path(__file__).resolve().parent
        self.title("Tailscale GUI")
        self.geometry("420x560")
        self.minsize(360, 480)

        self._task_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._exit_node_values: dict[str, str] = {}
        self._button_icons: dict[str, tk.BitmapImage] = {}
        self._latest_backend_state = "Unknown"
        self._exit_node_active = False
        self._active_exit_node_label = ""
        self._active_exit_node_ip = ""
        self._tray_icon = None
        self._tray_thread: threading.Thread | None = None
        self._gtk_indicator = None
        self._gtk_thread: threading.Thread | None = None
        self._gtk_main_started = False
        self._closing = False
        self._feedback_clear_job: str | None = None

        # Live state watching (`tailscale debug watch-ipn`).
        self._watch_proc: subprocess.Popen[str] | None = None
        self._watch_thread: threading.Thread | None = None
        self._watch_debounce_job: str | None = None
        self._tray_icon_path = Path.home() / ".cache" / "tailscale-gui" / "tray-icon.png"

        self._resolve_fonts()
        self._setup_theme()
        self._setup_window_icon()
        self._load_button_icons()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self._setup_tray_icon()
        if start_minimized and TRAY_SUPPORTED:
            self.after(250, self._hide_window)
        self.after(100, self._process_queue)
        self.after(400, self.refresh_status)
        self.after(600, self._start_ipn_watcher)

    def _resolve_fonts(self) -> None:
        """Pick the first font family the system actually provides.

        Tk's defaults vary wildly between distros, so the hierarchy is pinned
        explicitly rather than left to whatever the theme happens to supply.
        """
        try:
            available = set(tkfont.families(self))
        except tk.TclError:
            available = set()

        def pick(stack: tuple[str, ...], fallback: str) -> str:
            for family in stack:
                if family in available:
                    return family
            return fallback

        ui = pick(FONT_STACK_UI, "TkDefaultFont")
        mono = pick(FONT_STACK_MONO, "TkFixedFont")

        self.font_body = (ui, 10)
        self.font_label = (ui, 9)
        self.font_heading = (ui, 16, "bold")
        self.font_subheading = (ui, 10)
        self.font_mono = (mono, 10)

    def _setup_theme(self) -> None:
        self.configure(background=COLOR_BG)
        style = ttk.Style(self)
        style.theme_use("clam")

        style.configure("TFrame", background=COLOR_BG)
        style.configure("Surface.TFrame", background=COLOR_SURFACE)
        style.configure(
            "Divider.TFrame",
            background=COLOR_BORDER,
        )
        style.configure("TLabel", background=COLOR_BG, foreground=COLOR_TEXT, font=self.font_body)
        style.configure("Muted.TLabel", background=COLOR_BG, foreground=COLOR_TEXT_MUTED, font=self.font_label)
        style.configure("Heading.TLabel", background=COLOR_BG, foreground=COLOR_TEXT, font=self.font_heading)
        style.configure(
            "Subheading.TLabel",
            background=COLOR_BG,
            foreground=COLOR_TEXT_MUTED,
            font=self.font_subheading,
        )
        style.configure("Value.TLabel", background=COLOR_BG, foreground=COLOR_TEXT, font=self.font_body)

        style.configure(
            "TButton",
            background=COLOR_BG,
            foreground=COLOR_TEXT,
            bordercolor=COLOR_BORDER_STRONG,
            lightcolor=COLOR_BORDER,
            darkcolor=COLOR_BORDER,
            padding=(PAD_MD, PAD_SM - 2),
            focusthickness=1,
            focuscolor=COLOR_TEXT_MUTED,
            font=self.font_body,
        )
        # White-fill inversion on hover is a strong monochrome affordance; keep it.
        style.map(
            "TButton",
            background=[("active", COLOR_TEXT), ("pressed", COLOR_TEXT)],
            foreground=[("active", COLOR_BG), ("pressed", COLOR_BG)],
            bordercolor=[("active", COLOR_TEXT), ("pressed", COLOR_TEXT)],
        )

        # Compact variant for the quick-command presets, which must fit four
        # across at the 360px minimum window width.
        style.configure("Preset.TButton", padding=(PAD_XS, PAD_XS - 1), font=self.font_label)

        style.configure(
            "TLabelframe",
            background=COLOR_BG,
            bordercolor=COLOR_BORDER,
            relief=tk.SOLID,
            borderwidth=1,
            padding=PAD_MD,
        )
        style.configure(
            "TLabelframe.Label",
            background=COLOR_BG,
            foreground=COLOR_TEXT_MUTED,
            font=self.font_label,
        )

        style.configure("TCheckbutton", background=COLOR_BG, foreground=COLOR_TEXT, font=self.font_body)
        style.map(
            "TCheckbutton",
            background=[("active", COLOR_BG)],
            foreground=[("active", COLOR_TEXT)],
            indicatorcolor=[("selected", COLOR_TEXT), ("!selected", COLOR_BG)],
        )

        style.configure(
            "TEntry",
            fieldbackground=COLOR_SURFACE,
            foreground=COLOR_TEXT,
            bordercolor=COLOR_BORDER,
            lightcolor=COLOR_BORDER,
            darkcolor=COLOR_BORDER,
            insertcolor=COLOR_TEXT,
            padding=PAD_XS,
        )
        style.map("TEntry", bordercolor=[("focus", COLOR_BORDER_STRONG)])

        style.configure(
            "TCombobox",
            fieldbackground=COLOR_SURFACE,
            foreground=COLOR_TEXT,
            background=COLOR_SURFACE,
            arrowcolor=COLOR_TEXT_MUTED,
            bordercolor=COLOR_BORDER,
            lightcolor=COLOR_BORDER,
            darkcolor=COLOR_BORDER,
            padding=PAD_XS,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", COLOR_SURFACE), ("disabled", COLOR_BG)],
            foreground=[("readonly", COLOR_TEXT), ("disabled", COLOR_TEXT_DISABLED)],
            selectbackground=[("readonly", COLOR_SURFACE)],
            selectforeground=[("readonly", COLOR_TEXT)],
            background=[("readonly", COLOR_SURFACE)],
            bordercolor=[("focus", COLOR_BORDER_STRONG)],
            arrowcolor=[("readonly", COLOR_TEXT_MUTED), ("disabled", COLOR_TEXT_DISABLED)],
        )

        # clam draws the notebook client area with lightcolor/darkcolor; left at
        # their defaults they render as a stark near-white frame.
        style.configure(
            "TNotebook",
            background=COLOR_BG,
            borderwidth=1,
            bordercolor=COLOR_BORDER,
            lightcolor=COLOR_BG,
            darkcolor=COLOR_BG,
            tabmargins=(0, 0, 0, 0),
        )
        style.configure(
            "TNotebook.Tab",
            background=COLOR_SURFACE,
            foreground=COLOR_TEXT_MUTED,
            bordercolor=COLOR_BORDER,
            lightcolor=COLOR_SURFACE,
            darkcolor=COLOR_SURFACE,
            padding=(PAD_MD, PAD_SM - 2),
            borderwidth=1,
            font=self.font_body,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", COLOR_BG), ("active", COLOR_HOVER)],
            foreground=[("selected", COLOR_TEXT), ("active", COLOR_TEXT)],
            bordercolor=[("selected", COLOR_BORDER_STRONG)],
            expand=[("selected", (0, 0, 0, 2))],
        )

        style.configure(
            "Treeview",
            background=COLOR_BG,
            fieldbackground=COLOR_BG,
            foreground=COLOR_TEXT,
            bordercolor=COLOR_BORDER,
            lightcolor=COLOR_BG,
            darkcolor=COLOR_BG,
            borderwidth=1,
            rowheight=24,
            font=self.font_body,
        )
        style.map(
            "Treeview",
            background=[("selected", COLOR_TEXT)],
            foreground=[("selected", COLOR_BG)],
        )
        style.configure(
            "Treeview.Heading",
            background=COLOR_SURFACE,
            foreground=COLOR_TEXT_MUTED,
            relief=tk.FLAT,
            bordercolor=COLOR_BORDER,
            padding=(PAD_SM, PAD_SM - 2),
            font=self.font_label,
        )
        style.map("Treeview.Heading", background=[("active", COLOR_HOVER)])

        style.configure(
            "TScrollbar",
            background=COLOR_BORDER,
            troughcolor=COLOR_BG,
            bordercolor=COLOR_BG,
            lightcolor=COLOR_BG,
            darkcolor=COLOR_BG,
            arrowcolor=COLOR_TEXT_MUTED,
            borderwidth=0,
        )
        style.map("TScrollbar", background=[("active", COLOR_BORDER_STRONG)])

        style.configure(
            "StatusInfo.TLabel", background=COLOR_BG, foreground=COLOR_TEXT_MUTED, font=self.font_label
        )
        style.configure(
            "StatusSuccess.TLabel", background=COLOR_BG, foreground=COLOR_SUCCESS, font=self.font_label
        )
        style.configure(
            "StatusError.TLabel", background=COLOR_BG, foreground=COLOR_ERROR, font=self.font_label
        )

    # ------------------------------------------------------------------
    # Logo / icon rendering
    #
    # Pillow cannot open SVG, so the mark is drawn here with ImageDraw and this
    # is the source of truth for every raster context (window icon, tray icon,
    # badge compositing). assets/icons/logo.svg carries the same design for
    # GTK/desktop consumers -- keep the two visually in sync by hand.
    # ------------------------------------------------------------------

    def _draw_logo_base(self, size: int = 128):
        """Render the monochrome mesh mark as an RGBA image."""
        if Image is None or ImageDraw is None:
            return None

        # Supersample then downscale so the circles keep clean edges at 16-24px.
        scale = 4
        canvas = size * scale
        image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)

        unit = canvas / 256.0
        center = canvas / 2.0
        offset = LOGO_NODE_OFFSET * unit

        draw.ellipse((0, 0, canvas - 1, canvas - 1), fill=COLOR_BG)

        corners = [
            (center - offset, center - offset),
            (center + offset, center - offset),
            (center - offset, center + offset),
            (center + offset, center + offset),
        ]

        spoke_width = max(1, int(round(LOGO_SPOKE_WIDTH * unit)))
        for x, y in corners:
            draw.line((center, center, x, y), fill=COLOR_TEXT, width=spoke_width)

        def dot(x: float, y: float, radius: float) -> None:
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=COLOR_TEXT)

        for x, y in corners:
            dot(x, y, LOGO_NODE_RADIUS * unit)
        dot(center, center, LOGO_HUB_RADIUS * unit)

        return image.resize((size, size), Image.Resampling.LANCZOS)

    def _setup_window_icon(self) -> None:
        image = self._draw_logo_base(256)
        if image is not None:
            try:
                import tempfile

                # Tk's PhotoImage cannot read PNG on older Tk builds, so go via PPM.
                flat = Image.new("RGB", image.size, COLOR_BG)
                flat.paste(image, mask=image.split()[3])
                tmp_path = ""
                try:
                    with tempfile.NamedTemporaryFile(suffix=".ppm", delete=False) as tmp:
                        tmp_path = tmp.name
                        flat.save(tmp, "PPM")
                    # Keep a reference; Tk does not own the PhotoImage.
                    self._window_icon_image = tk.PhotoImage(file=tmp_path)
                    self.iconphoto(False, self._window_icon_image)
                finally:
                    if tmp_path:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                return
            except Exception:
                pass

        # Fallback for systems without Pillow.
        xbm_path = self.base_dir / "assets" / "icons" / "app.xbm"
        if xbm_path.exists():
            try:
                self.iconbitmap(f"@{xbm_path}")
            except tk.TclError:
                pass

    def _load_button_icons(self) -> None:
        names = {
            "refresh": "refresh.xbm",
            "up": "up.xbm",
            "down": "down.xbm",
            "login": "login.xbm",
            "web": "web.xbm",
            "apply": "apply.xbm",
            "clear": "clear.xbm",
            "run": "run.xbm",
        }

        for key, filename in names.items():
            icon_path = self.base_dir / "assets" / "icons" / filename
            if not icon_path.exists():
                continue
            try:
                icon = tk.BitmapImage(file=f"@{icon_path}", foreground=COLOR_TEXT, background=COLOR_BG)
                self._button_icons[key] = icon
            except tk.TclError:
                continue

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=PAD_MD)
        root.pack(fill=tk.BOTH, expand=True)

        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.dashboard_tab = ttk.Frame(self.notebook, padding=PAD_LG)
        self.devices_tab = ttk.Frame(self.notebook, padding=PAD_MD)
        self.commands_tab = ttk.Frame(self.notebook, padding=PAD_MD)

        self.notebook.add(self.dashboard_tab, text="Dashboard")
        self.notebook.add(self.devices_tab, text="Devices")
        self.notebook.add(self.commands_tab, text="Advanced")

        self._build_dashboard_tab()
        self._build_devices_tab()
        self._build_commands_tab()

        self.feedback_var = tk.StringVar(value="Ready")
        self.feedback_label = ttk.Label(root, textvariable=self.feedback_var, style="StatusInfo.TLabel", anchor=tk.W)
        self.feedback_label.pack(fill=tk.X, pady=(PAD_SM, 0))

    def _add_divider(self, parent: tk.Widget, pady: tuple[int, int]) -> None:
        ttk.Frame(parent, style="Divider.TFrame", height=1).pack(fill=tk.X, pady=pady)

    def _build_dashboard_tab(self) -> None:
        self.backend_state_var = tk.StringVar(value="Unknown")
        self.self_dns_var = tk.StringVar(value="-")
        self.self_ip_var = tk.StringVar(value="-")
        self.tailnet_var = tk.StringVar(value="-")
        self.status_headline_var = tk.StringVar(value="Unknown")
        self.exit_node_status_var = tk.StringVar(value="Exit node: not in use")

        # --- Zone 1: headline state ------------------------------------
        header = ttk.Frame(self.dashboard_tab)
        header.pack(fill=tk.X, pady=(0, PAD_MD))

        dot_size = 14
        self.status_dot = tk.Canvas(
            header,
            width=dot_size,
            height=dot_size,
            background=COLOR_BG,
            highlightthickness=0,
            borderwidth=0,
        )
        self.status_dot.pack(side=tk.LEFT, padx=(0, PAD_SM), pady=(PAD_XS, 0), anchor=tk.N)
        self._status_dot_id = self.status_dot.create_oval(
            2, 2, dot_size - 2, dot_size - 2, fill=COLOR_ERROR, outline=COLOR_ERROR
        )

        header_text = ttk.Frame(header)
        header_text.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(header_text, textvariable=self.status_headline_var, style="Heading.TLabel").pack(anchor=tk.W)
        ttk.Label(header_text, textvariable=self.self_dns_var, style="Subheading.TLabel").pack(anchor=tk.W)
        ttk.Label(header_text, textvariable=self.exit_node_status_var, style="Muted.TLabel").pack(
            anchor=tk.W, pady=(PAD_XS, 0)
        )

        self._add_divider(self.dashboard_tab, (0, PAD_MD))

        # --- Zone 2: details -------------------------------------------
        details = ttk.Frame(self.dashboard_tab)
        details.pack(fill=tk.X)
        details.columnconfigure(1, weight=1)

        rows = [
            ("Backend state", self.backend_state_var),
            ("Tailscale IP", self.self_ip_var),
            ("Tailnet", self.tailnet_var),
        ]
        for row_idx, (label, var) in enumerate(rows):
            ttk.Label(details, text=label, style="Muted.TLabel", width=14).grid(
                row=row_idx, column=0, sticky=tk.W, padx=(0, PAD_MD), pady=2
            )
            ttk.Label(details, textvariable=var, style="Value.TLabel").grid(
                row=row_idx, column=1, sticky=tk.EW, pady=2
            )

        self._add_divider(self.dashboard_tab, (PAD_MD, PAD_MD))

        # --- Zone 3: actions -------------------------------------------
        action_frame = ttk.Frame(self.dashboard_tab)
        action_frame.pack(fill=tk.X)

        action_top = ttk.Frame(action_frame)
        action_top.pack(fill=tk.X, pady=(0, PAD_SM))
        action_bottom = ttk.Frame(action_frame)
        action_bottom.pack(fill=tk.X)

        ttk.Button(
            action_top,
            text=" Refresh",
            image=self._button_icons.get("refresh"),
            compound=tk.LEFT,
            command=self.refresh_status,
        ).pack(side=tk.LEFT, padx=(0, PAD_XS))
        ttk.Button(
            action_top,
            text=" Connect",
            image=self._button_icons.get("up"),
            compound=tk.LEFT,
            command=lambda: self.run_simple(["up"]),
        ).pack(side=tk.LEFT, padx=(0, PAD_XS))
        ttk.Button(
            action_top,
            text=" Disconnect",
            image=self._button_icons.get("down"),
            compound=tk.LEFT,
            command=lambda: self.run_simple(["down"]),
        ).pack(side=tk.LEFT, padx=(0, PAD_XS))

        ttk.Button(
            action_bottom,
            text=" Login",
            image=self._button_icons.get("login"),
            compound=tk.LEFT,
            command=lambda: self.run_simple(["login"]),
        ).pack(side=tk.LEFT, padx=(0, PAD_XS))
        ttk.Button(
            action_bottom,
            text=" Admin Console",
            image=self._button_icons.get("web"),
            compound=tk.LEFT,
            command=lambda: self.run_simple(["web"]),
        ).pack(side=tk.LEFT, padx=(0, PAD_XS))
        ttk.Button(action_bottom, text="Minimize To Tray", command=self._hide_window).pack(side=tk.LEFT)

        # --- Exit node controls ----------------------------------------
        exit_frame = ttk.LabelFrame(self.dashboard_tab, text="EXIT NODE", padding=PAD_MD)
        exit_frame.pack(fill=tk.X, pady=(PAD_MD, 0))
        exit_frame.columnconfigure(1, weight=1)

        self.exit_node_var = tk.StringVar(value="")
        self.allow_lan_var = tk.BooleanVar(value=False)

        ttk.Label(exit_frame, text="Route via", style="Muted.TLabel").grid(row=0, column=0, sticky=tk.W)
        self.exit_node_combo = ttk.Combobox(exit_frame, textvariable=self.exit_node_var, state="readonly")
        self.exit_node_combo.grid(row=0, column=1, sticky=tk.EW, padx=(PAD_MD, 0))

        ttk.Checkbutton(
            exit_frame,
            text="Allow LAN access while using exit node",
            variable=self.allow_lan_var,
        ).grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(PAD_MD, PAD_SM))

        button_row = ttk.Frame(exit_frame)
        button_row.grid(row=2, column=0, columnspan=2, sticky=tk.EW)
        button_row.columnconfigure(0, weight=1)
        button_row.columnconfigure(1, weight=1)
        ttk.Button(
            button_row,
            text=" Apply Exit Node",
            image=self._button_icons.get("apply"),
            compound=tk.LEFT,
            command=self.set_selected_exit_node,
        ).grid(row=0, column=0, sticky=tk.EW, padx=(0, PAD_XS))
        ttk.Button(
            button_row,
            text=" Disable Exit Node",
            image=self._button_icons.get("clear"),
            compound=tk.LEFT,
            command=self.disable_exit_node,
        ).grid(row=0, column=1, sticky=tk.EW, padx=(PAD_XS, 0))

    def _build_devices_tab(self) -> None:
        controls = ttk.Frame(self.devices_tab)
        controls.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(
            controls,
            text=" Refresh Device List",
            image=self._button_icons.get("refresh"),
            compound=tk.LEFT,
            command=self.refresh_status,
        ).pack(side=tk.LEFT)

        columns = ("name", "ip", "os", "online", "exit")
        tree_wrap = ttk.Frame(self.devices_tab)
        tree_wrap.pack(fill=tk.BOTH, expand=True)

        self.devices_tree = ttk.Treeview(tree_wrap, columns=columns, show="headings", height=10)
        # Subtle banding makes long peer lists easier to scan.
        self.devices_tree.tag_configure("even", background=COLOR_BG)
        self.devices_tree.tag_configure("odd", background=COLOR_ROW_ALT)
        self.devices_tree.heading("name", text="Name")
        self.devices_tree.heading("ip", text="Tailscale IP")
        self.devices_tree.heading("os", text="OS")
        self.devices_tree.heading("online", text="Online")
        self.devices_tree.heading("exit", text="Exit Node")

        # Widths chosen to fit the default window without a horizontal scrollbar.
        self.devices_tree.column("name", width=138, minwidth=100)
        self.devices_tree.column("ip", width=100, minwidth=92)
        self.devices_tree.column("os", width=60, minwidth=50, anchor=tk.CENTER)
        self.devices_tree.column("online", width=52, minwidth=48, anchor=tk.CENTER)
        self.devices_tree.column("exit", width=62, minwidth=55, anchor=tk.CENTER)

        self.devices_tree.column("name", stretch=True)
        self.devices_tree.column("ip", stretch=True)
        self.devices_tree.column("os", stretch=False)
        self.devices_tree.column("online", stretch=False)
        self.devices_tree.column("exit", stretch=False)

        tree_scroll_y = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self.devices_tree.yview)
        tree_scroll_x = ttk.Scrollbar(tree_wrap, orient=tk.HORIZONTAL, command=self.devices_tree.xview)
        self.devices_tree.configure(yscrollcommand=tree_scroll_y.set, xscrollcommand=tree_scroll_x.set)

        self.devices_tree.grid(row=0, column=0, sticky=tk.NSEW)
        tree_scroll_y.grid(row=0, column=1, sticky=tk.NS)
        tree_scroll_x.grid(row=1, column=0, sticky=tk.EW)
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

    def _build_commands_tab(self) -> None:
        helper = ttk.Label(
            self.commands_tab,
            text="Run any tailscale CLI args here (example: set --accept-routes=true).",
            style="Muted.TLabel",
            wraplength=380,
            justify=tk.LEFT,
        )
        helper.pack(anchor=tk.W, fill=tk.X, pady=(0, PAD_SM))
        # Wrap against the tab width, not the label's own width -- binding to the
        # label makes it shrink itself on every wrap.
        self.commands_tab.bind(
            "<Configure>",
            lambda e, w=helper: w.configure(wraplength=max(200, e.width - PAD_SM)),
        )

        entry_row = ttk.Frame(self.commands_tab)
        entry_row.pack(fill=tk.X)

        self.command_var = tk.StringVar(value="status")
        entry = ttk.Entry(entry_row, textvariable=self.command_var, font=self.font_mono)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, PAD_SM))
        entry.bind("<Return>", lambda _e: self.run_advanced())

        ttk.Button(
            entry_row,
            text=" Run",
            image=self._button_icons.get("run"),
            compound=tk.LEFT,
            command=self.run_advanced,
        ).pack(side=tk.LEFT)

        # Label above the buttons rather than beside them, so the row does not
        # overflow and clip presets at narrow window widths.
        ttk.Label(self.commands_tab, text="Quick commands", style="Muted.TLabel").pack(
            anchor=tk.W, pady=(PAD_MD, PAD_XS)
        )
        presets = ttk.Frame(self.commands_tab)
        presets.pack(fill=tk.X, pady=(0, PAD_MD))

        # Grid with uniform columns so the presets always fit the width instead
        # of overflowing and clipping the last button.
        preset_commands = ("status", "status --json", "netcheck", "ip")
        for col, text in enumerate(preset_commands):
            presets.columnconfigure(col, weight=1, uniform="preset")
            ttk.Button(
                presets,
                text=text,
                style="Preset.TButton",
                command=lambda value=text: self._set_command(value),
            ).grid(
                row=0,
                column=col,
                sticky=tk.EW,
                padx=(0 if col == 0 else PAD_XS, 0),
            )

        output_frame = ttk.LabelFrame(self.commands_tab, text="COMMAND OUTPUT", padding=PAD_SM)
        output_frame.pack(fill=tk.BOTH, expand=True)

        self.output_text = tk.Text(
            output_frame,
            wrap=tk.WORD,
            height=10,
            bg=COLOR_SURFACE,
            fg=COLOR_TEXT,
            insertbackground=COLOR_TEXT,
            selectbackground=COLOR_TEXT,
            selectforeground=COLOR_BG,
            font=self.font_mono,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=COLOR_BORDER,
            highlightcolor=COLOR_BORDER,
            borderwidth=0,
            padx=PAD_SM,
            pady=PAD_SM,
        )
        text_scroll = ttk.Scrollbar(output_frame, orient=tk.VERTICAL, command=self.output_text.yview)
        self.output_text.configure(yscrollcommand=text_scroll.set)
        self.output_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        text_scroll.pack(side=tk.RIGHT, fill=tk.Y)

    def _set_command(self, value: str) -> None:
        self.command_var.set(value)

    def _set_feedback(self, level: str, message: str, auto_reset: bool = True) -> None:
        if self._feedback_clear_job is not None:
            self.after_cancel(self._feedback_clear_job)
            self._feedback_clear_job = None

        style_name = "StatusInfo.TLabel"
        if level == "success":
            style_name = "StatusSuccess.TLabel"
        elif level == "error":
            style_name = "StatusError.TLabel"

        self.feedback_var.set(message)
        self.feedback_label.configure(style=style_name)

        if auto_reset:
            self._feedback_clear_job = self.after(9000, lambda: self._set_feedback("info", "Ready", auto_reset=False))

    def _format_action_name(self, args: list[str]) -> str:
        if not args:
            return "Command"

        cmd = args[0]
        if cmd == "up":
            return "Connect"
        if cmd == "down":
            return "Disconnect"
        if cmd == "login":
            return "Login"
        if cmd == "web":
            return "Open admin console"
        if cmd == "status":
            return "Refresh status"
        if cmd == "set":
            for arg in args[1:]:
                if arg == "--exit-node=":
                    return "Disable exit node"
                if arg.startswith("--exit-node="):
                    return "Set exit node"
            return "Update settings"
        return f"Run {' '.join(args)}"

    def _show_action_feedback(self, action_name: str, result: CommandResult) -> None:
        if result.ok:
            self._set_feedback("success", f"[OK] {action_name} succeeded")
            return

        details = result.stderr or result.stdout or f"exit code {result.returncode}"
        summary = details.splitlines()[0].strip()
        if len(summary) > 90:
            summary = summary[:87] + "..."
        self._set_feedback("error", f"[ERROR] {action_name} failed: {summary}")

    def _process_queue(self) -> None:
        while True:
            try:
                event, payload = self._task_queue.get_nowait()
            except queue.Empty:
                break

            if event == "command_result":
                if isinstance(payload, tuple):
                    result, action_name = payload
                else:
                    result = payload
                    args = result.command[1:] if len(result.command) > 1 else []
                    action_name = self._format_action_name(args)
                self._print_command_result(result)
                self._show_action_feedback(action_name, result)
            elif event == "status_loaded":
                if len(payload) == 3:
                    status_data, command_result, quiet = payload
                else:
                    status_data, command_result = payload
                    quiet = False
                self._apply_status(status_data)
                if not quiet:
                    self._print_command_result(command_result)
            elif event == "error":
                messagebox.showerror("Tailscale GUI", payload)

        self.after(100, self._process_queue)

    def _run_background(self, callback, *args) -> None:
        def job() -> None:
            try:
                callback(*args)
            except Exception as exc:
                self._task_queue.put(("error", str(exc)))

        threading.Thread(target=job, daemon=True).start()

    def _print_command_result(self, result: CommandResult) -> None:
        self.output_text.delete("1.0", tk.END)
        command_line = " ".join(shlex.quote(c) for c in result.command)

        chunks = [
            f"$ {command_line}",
            f"exit code: {result.returncode}",
            "",
        ]
        if result.stdout:
            chunks.append("stdout:")
            chunks.append(result.stdout)
            chunks.append("")
        if result.stderr:
            chunks.append("stderr:")
            chunks.append(result.stderr)

        self.output_text.insert("1.0", "\n".join(chunks).strip() + "\n")

        if not result.ok and "permission" in result.stderr.lower():
            messagebox.showwarning(
                "Permission issue",
                "Tailscale command failed due to permissions. Run with appropriate privileges.",
            )

    def run_simple(self, args: list[str]) -> None:
        self._run_background(self._run_simple_bg, args)

    def _run_simple_bg(self, args: list[str]) -> None:
        result = TailscaleCLI.run_with_privilege_fallback(args)
        action_name = self._format_action_name(args)
        self._task_queue.put(("command_result", (result, action_name)))
        if result.ok and args and args[0] in {"up", "down", "login", "set"}:
            status_data, status_result = TailscaleCLI.status_json()
            if status_data is not None:
                self._task_queue.put(("status_loaded", (status_data, status_result)))

    def refresh_status(self) -> None:
        self._run_background(self._refresh_status_bg)

    def _refresh_status_bg(self, quiet: bool = False) -> None:
        """Fetch status. `quiet` suppresses console/feedback output, so
        watcher-triggered refreshes do not clobber the user's command output."""
        status_data, command_result = TailscaleCLI.status_json()
        if status_data is None:
            if not quiet:
                self._task_queue.put(("command_result", command_result))
            return
        self._task_queue.put(("status_loaded", (status_data, command_result, quiet)))

    def _detect_exit_node(self, status_data: dict[str, Any]) -> None:
        """Work out whether this device is currently routing via an exit node.

        `ExitNodeOption` (used elsewhere) only means a peer *can* serve as one.
        The top-level `ExitNodeStatus` key is the modern signal; the per-peer
        `ExitNode` bool is the fallback, since availability varies by tailscaled
        version.
        """
        active = False
        label = ""
        ip = ""

        exit_status = status_data.get("ExitNodeStatus")
        if exit_status:
            active = True

        for peer in status_data.get("Peer", {}).values():
            if peer.get("ExitNode"):
                active = True
                ips = peer.get("TailscaleIPs", [])
                ip = ips[0] if ips else ""
                label = self._short_name(peer.get("DNSName", "")) or ip
                break

        if active and not ip and isinstance(exit_status, dict):
            status_ips = exit_status.get("TailscaleIPs") or []
            if status_ips:
                ip = str(status_ips[0]).split("/")[0]
                label = label or ip

        self._exit_node_active = active
        self._active_exit_node_label = label
        self._active_exit_node_ip = ip

    def _apply_status(self, status_data: dict[str, Any]) -> None:
        backend_state = status_data.get("BackendState", "Unknown")
        self._latest_backend_state = backend_state
        self.backend_state_var.set(backend_state)

        self_info = status_data.get("Self", {})
        self.self_dns_var.set((self_info.get("DNSName", "") or "").rstrip(".") or "-")

        self_ips = self_info.get("TailscaleIPs", [])
        self.self_ip_var.set(self_ips[0] if self_ips else "-")

        current_tailnet = status_data.get("CurrentTailnet", {})
        self.tailnet_var.set(current_tailnet.get("Name", "-"))

        self._detect_exit_node(status_data)
        self._fill_devices(status_data)
        self._fill_exit_nodes(status_data)
        self._update_status_header()
        self._refresh_tray_menu()
        self._update_tray_icon()

    def _update_status_header(self) -> None:
        """Mirror the tray badge colours inside the window."""
        connected = self._is_connected()
        color = COLOR_SUCCESS if connected else COLOR_ERROR
        self.status_dot.itemconfigure(self._status_dot_id, fill=color, outline=color)

        if connected:
            headline = "Connected"
        elif self._latest_backend_state == "NeedsLogin":
            headline = "Login required"
        elif self._latest_backend_state == "Stopped":
            headline = "Disconnected"
        else:
            headline = self._latest_backend_state or "Unknown"
        self.status_headline_var.set(headline)

        if self._exit_node_active:
            target = self._active_exit_node_label or "active"
            self.exit_node_status_var.set(f"Exit node: {target}")
        else:
            self.exit_node_status_var.set("Exit node: not in use")

    def _fill_devices(self, status_data: dict[str, Any]) -> None:
        for item in self.devices_tree.get_children(""):
            self.devices_tree.delete(item)

        peers = status_data.get("Peer", {})
        for row_idx, peer in enumerate(peers.values()):
            name = self._short_name(peer.get("DNSName", "")) or "Unknown"
            ips = peer.get("TailscaleIPs", [])
            ip = ips[0] if ips else "-"
            os_name = peer.get("OS", "-")
            online = "Yes" if peer.get("Online") else "No"
            exit_opt = "Yes" if peer.get("ExitNodeOption") else "No"

            tag = "odd" if row_idx % 2 else "even"
            self.devices_tree.insert("", tk.END, values=(name, ip, os_name, online, exit_opt), tags=(tag,))

    def _fill_exit_nodes(self, status_data: dict[str, Any]) -> None:
        peers = status_data.get("Peer", {})
        candidates: dict[str, str] = {}

        for peer in peers.values():
            if not peer.get("ExitNodeOption"):
                continue
            name = self._short_name(peer.get("DNSName", "")) or "Unknown"
            ips = peer.get("TailscaleIPs", [])
            if not ips:
                continue
            candidates[f"{name} ({ips[0]})"] = ips[0]

        self._exit_node_values = candidates

        values = list(candidates.keys())
        self.exit_node_combo["values"] = values
        if values and not self.exit_node_var.get():
            self.exit_node_var.set(values[0])
        if not values:
            self.exit_node_var.set("")

    def set_selected_exit_node(self) -> None:
        selection = self.exit_node_var.get().strip()
        if not selection:
            self._set_feedback("error", "[ERROR] Set exit node failed: no exit node selected")
            messagebox.showinfo("Exit node", "No exit node is available in your tailnet.")
            return

        node_ip = self._exit_node_values.get(selection)
        if not node_ip:
            self._set_feedback("error", "[ERROR] Set exit node failed: selected node not found")
            messagebox.showerror("Exit node", "Could not resolve the selected exit node.")
            return

        args = ["set", f"--exit-node={node_ip}"]
        if self.allow_lan_var.get():
            args.append("--exit-node-allow-lan-access=true")

        self.run_simple(args)

    def disable_exit_node(self) -> None:
        self.run_simple(["set", "--exit-node="])

    def run_advanced(self) -> None:
        raw = self.command_var.get().strip()
        if not raw:
            self._set_feedback("error", "[ERROR] Advanced command failed: command is empty")
            return

        try:
            args = shlex.split(raw)
        except ValueError as exc:
            self._set_feedback("error", f"[ERROR] Advanced command parse failed: {exc}")
            messagebox.showerror("Invalid command", str(exc))
            return

        if not args:
            self._set_feedback("error", "[ERROR] Advanced command failed: no arguments")
            return

        self.run_simple(args)

    def _is_connected(self) -> bool:
        return self._latest_backend_state == "Running"

    @staticmethod
    def _short_name(dns_name: str) -> str:
        """`frankfurt-relay.tailnet.ts.net.` -> `frankfurt-relay`.

        Every peer shares the tailnet suffix, so it is pure noise in lists.
        """
        return (dns_name or "").rstrip(".").split(".")[0]

    def _is_active_exit_node(self, label: str, ip: str) -> bool:
        # Match on IP: labels are display strings and not stable identifiers.
        return self._exit_node_active and bool(ip) and ip == self._active_exit_node_ip

    def _compose_tray_image(self, size: int = 128):
        """Base mark plus state badges: arrow top-left, status dot top-right.

        The two badges are deliberately different *shapes* so they are never
        confused: colour alone encodes connection state, the arrow encodes exit
        node usage regardless of colour.
        """
        base = self._draw_logo_base(size)
        if base is None:
            return None

        image = base.copy()
        draw = ImageDraw.Draw(image)

        # Sized generously: trays commonly render at 22px, where a smaller
        # badge collapses into an unreadable smudge.
        badge = size * 0.40
        outline_width = max(1, int(round(size / 64)))

        # Status dot, top-right.
        dot_color = COLOR_SUCCESS if self._is_connected() else COLOR_ERROR
        x1, y1 = size - badge, 0.0
        draw.ellipse(
            (x1, y1, x1 + badge - 1, y1 + badge - 1),
            fill=dot_color,
            outline=COLOR_BG,
            width=outline_width,
        )

        # Exit-node arrow, top-left. Drawn only while an exit node is in use.
        if self._exit_node_active:
            draw.ellipse(
                (0, 0, badge - 1, badge - 1),
                fill=COLOR_TEXT,
                outline=COLOR_BG,
                width=outline_width,
            )
            # North-east arrow inside the badge. Kept chunky (thick shaft, large
            # head) so it survives being drawn a handful of pixels wide.
            c = badge / 2.0
            arm = badge * 0.26
            shaft = max(1, int(round(badge / 6)))
            draw.line(
                (c - arm, c + arm, c + arm * 0.45, c - arm * 0.45),
                fill=COLOR_BG,
                width=shaft,
            )
            head = arm * 1.15
            draw.polygon(
                [
                    (c + head, c - head),
                    (c - head * 0.30, c - head),
                    (c + head, c + head * 0.30),
                ],
                fill=COLOR_BG,
            )

        return image

    def _create_tray_image(self):
        if not TRAY_SUPPORTED:
            return None
        return self._compose_tray_image(128)

    def _update_tray_icon(self) -> None:
        """Push a freshly composed icon to whichever tray backend is live."""
        image = self._compose_tray_image(128)
        if image is None:
            return

        if self._gtk_indicator is not None and GTK_TRAY_SUPPORTED:
            # AppIndicator takes a file path. Write to a temp file and rename
            # atomically so GTK can never read a half-written PNG.
            try:
                self._tray_icon_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = self._tray_icon_path.with_suffix(".png.tmp")
                image.save(tmp_path, "PNG")
                os.replace(tmp_path, self._tray_icon_path)
            except Exception:
                return

            icon_path = str(self._tray_icon_path)
            # GTK objects are only safe to touch on the GTK mainloop thread.
            try:
                GLib.idle_add(lambda: self._gtk_indicator.set_icon_full(icon_path, "Tailscale GUI"))
            except Exception:
                pass
            return

        if not TRAY_SUPPORTED or self._tray_icon is None:
            return
        try:
            self._tray_icon.icon = image
        except Exception:
            pass

    def _setup_tray_icon(self) -> None:
        if GTK_TRAY_SUPPORTED:
            self._setup_gtk_indicator()
            return

        if not TRAY_SUPPORTED:
            return

        image = self._create_tray_image()
        if image is None:
            return

        self._tray_icon = pystray.Icon(
            "tailscale-gui",
            image,
            "Tailscale GUI",
            self._build_tray_menu(),
        )
        self._tray_thread = threading.Thread(target=self._tray_icon.run, daemon=True)
        self._tray_thread.start()

    def _build_tray_menu(self):
        if not TRAY_SUPPORTED or self._tray_icon is None:
            return None

        state_label = pystray.MenuItem(
            f"State: {self._latest_backend_state}",
            lambda _icon, _item: None,
            enabled=False,
        )

        exit_nodes: list[Any] = []
        for label, ip in sorted(self._exit_node_values.items()):
            prefix = "* " if self._is_active_exit_node(label, ip) else "   "
            exit_nodes.append(
                pystray.MenuItem(
                    f"{prefix}{label}",
                    lambda _icon, _item, node_ip=ip: self.after(0, self.run_simple, ["set", f"--exit-node={node_ip}"]),
                )
            )

        if not exit_nodes:
            exit_nodes.append(
                pystray.MenuItem("No exit nodes available", lambda _icon, _item: None, enabled=False)
            )

        exit_nodes.append(
            pystray.MenuItem(
                "Disable Exit Node",
                lambda _icon, _item: self.after(0, self.disable_exit_node),
            )
        )

        return pystray.Menu(
            state_label,
            pystray.MenuItem(
                "Open Tailscale GUI",
                lambda _icon, _item: self.after(0, self._show_window),
                default=True,
            ),
            pystray.MenuItem("Show Window", lambda _icon, _item: self.after(0, self._show_window)),
            pystray.MenuItem("Hide Window", lambda _icon, _item: self.after(0, self._hide_window)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Connect", lambda _icon, _item: self.after(0, self.run_simple, ["up"])),
            pystray.MenuItem("Disconnect", lambda _icon, _item: self.after(0, self.run_simple, ["down"])),
            pystray.MenuItem("Refresh", lambda _icon, _item: self.after(0, self.refresh_status)),
            pystray.MenuItem("Exit Nodes", pystray.Menu(*exit_nodes)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda _icon, _item: self.after(0, self._quit_application)),
        )

    def _refresh_tray_menu(self) -> None:
        if self._gtk_indicator is not None and GTK_TRAY_SUPPORTED:
            self._refresh_gtk_menu()
            return

        if not TRAY_SUPPORTED or self._tray_icon is None:
            return
        self._tray_icon.menu = self._build_tray_menu()
        try:
            self._tray_icon.update_menu()
        except Exception:
            pass

    def _setup_gtk_indicator(self) -> None:
        # Prefer a composed PNG so the state badges are present on first render;
        # fall back to the flat SVG if Pillow is unavailable.
        icon_path = str(self.base_dir / "assets" / "icons" / "logo.svg")
        image = self._compose_tray_image(128)
        if image is not None:
            try:
                self._tray_icon_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = self._tray_icon_path.with_suffix(".png.tmp")
                image.save(tmp_path, "PNG")
                os.replace(tmp_path, self._tray_icon_path)
                icon_path = str(self._tray_icon_path)
            except Exception:
                pass

        def gtk_bootstrap() -> None:
            self._gtk_indicator = AppIndicator3.Indicator.new(
                "tailscale-gui",
                icon_path,
                AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
            )
            self._gtk_indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self._gtk_indicator.set_menu(self._build_gtk_menu())
            self._gtk_main_started = True
            Gtk.main()

        self._gtk_thread = threading.Thread(target=gtk_bootstrap, daemon=True)
        self._gtk_thread.start()

    def _build_gtk_menu(self):
        menu = Gtk.Menu()

        state_text = f"State: {self._latest_backend_state}"
        if self._exit_node_active:
            state_text += f" (exit node: {self._active_exit_node_label or 'active'})"
        state_item = Gtk.MenuItem(label=state_text)
        state_item.set_sensitive(False)
        menu.append(state_item)

        menu.append(Gtk.SeparatorMenuItem())

        show_item = Gtk.MenuItem(label="Open Tailscale GUI")
        show_item.connect("activate", lambda _w: self.after(0, self._show_window))
        menu.append(show_item)

        hide_item = Gtk.MenuItem(label="Hide Window")
        hide_item.connect("activate", lambda _w: self.after(0, self._hide_window))
        menu.append(hide_item)

        menu.append(Gtk.SeparatorMenuItem())

        connect_item = Gtk.MenuItem(label="Connect")
        connect_item.connect("activate", lambda _w: self.after(0, self.run_simple, ["up"]))
        menu.append(connect_item)

        disconnect_item = Gtk.MenuItem(label="Disconnect")
        disconnect_item.connect("activate", lambda _w: self.after(0, self.run_simple, ["down"]))
        menu.append(disconnect_item)

        refresh_item = Gtk.MenuItem(label="Refresh")
        refresh_item.connect("activate", lambda _w: self.after(0, self.refresh_status))
        menu.append(refresh_item)

        exit_nodes_root = Gtk.MenuItem(label="Exit Nodes")
        exit_nodes_menu = Gtk.Menu()
        for label, ip in sorted(self._exit_node_values.items()):
            prefix = "✓ " if self._is_active_exit_node(label, ip) else "   "
            item = Gtk.MenuItem(label=f"{prefix}{label}")
            item.connect("activate", lambda _w, node_ip=ip: self.after(0, self.run_simple, ["set", f"--exit-node={node_ip}"]))
            exit_nodes_menu.append(item)

        if not self._exit_node_values:
            none_item = Gtk.MenuItem(label="No exit nodes available")
            none_item.set_sensitive(False)
            exit_nodes_menu.append(none_item)

        disable_item = Gtk.MenuItem(label="Disable Exit Node")
        disable_item.connect("activate", lambda _w: self.after(0, self.disable_exit_node))
        exit_nodes_menu.append(disable_item)

        exit_nodes_root.set_submenu(exit_nodes_menu)
        menu.append(exit_nodes_root)

        menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda _w: self.after(0, self._quit_application))
        menu.append(quit_item)

        menu.show_all()
        return menu

    def _refresh_gtk_menu(self) -> None:
        if self._gtk_indicator is None or not GTK_TRAY_SUPPORTED:
            return

        GLib.idle_add(lambda: self._gtk_indicator.set_menu(self._build_gtk_menu()))

    # ------------------------------------------------------------------
    # Live state watching
    # ------------------------------------------------------------------

    def _start_ipn_watcher(self) -> None:
        """Follow tailscaled's IPN bus so state changes made outside the GUI
        (e.g. `sudo tailscale up` in a terminal) update the tray badge.

        `debug watch-ipn` is not a stability-guaranteed CLI surface, so the
        event payload is deliberately ignored -- any event just triggers the
        normal status refresh, and the reader restarts with backoff if the
        subprocess dies or the subcommand is unavailable.
        """
        if self._watch_thread is not None:
            return

        def reader() -> None:
            backoff = 5
            while not self._closing:
                try:
                    proc = subprocess.Popen(
                        [TailscaleCLI.binary, "debug", "watch-ipn"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        bufsize=1,
                    )
                except (FileNotFoundError, OSError):
                    return

                self._watch_proc = proc
                saw_event = False
                try:
                    for line in proc.stdout or []:
                        if self._closing:
                            break
                        if not line.strip():
                            continue
                        saw_event = True
                        self._schedule_watch_refresh()
                except Exception:
                    pass
                finally:
                    self._watch_proc = None
                    try:
                        proc.kill()
                    except Exception:
                        pass

                if self._closing:
                    return

                # Reset backoff if the stream did useful work before dying.
                backoff = 5 if saw_event else min(backoff * 2, 60)
                for _ in range(backoff * 10):
                    if self._closing:
                        return
                    time.sleep(0.1)

        self._watch_thread = threading.Thread(target=reader, daemon=True)
        self._watch_thread.start()

    def _schedule_watch_refresh(self) -> None:
        """Debounce bursts of IPN events into a single status refresh."""
        try:
            self.after(0, self._debounce_watch_refresh)
        except RuntimeError:
            pass

    def _debounce_watch_refresh(self) -> None:
        if self._closing:
            return
        if self._watch_debounce_job is not None:
            try:
                self.after_cancel(self._watch_debounce_job)
            except Exception:
                pass
        self._watch_debounce_job = self.after(300, self._run_watch_refresh)

    def _run_watch_refresh(self) -> None:
        self._watch_debounce_job = None
        if self._closing:
            return
        # Quiet: a background refresh must not clobber the command console.
        self._run_background(self._refresh_status_bg, True)

    def _stop_ipn_watcher(self) -> None:
        proc = self._watch_proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _hide_window(self) -> None:
        self.withdraw()

    def _show_window(self) -> None:
        self.deiconify()
        self.lift()
        self.focus_force()

    def _on_window_close(self) -> None:
        if self._closing:
            return
        if self._gtk_indicator is not None or (TRAY_SUPPORTED and self._tray_icon is not None):
            self._hide_window()
            return
        self._quit_application()

    def _quit_application(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._stop_ipn_watcher()
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        if self._gtk_main_started and GTK_TRAY_SUPPORTED:
            try:
                GLib.idle_add(Gtk.main_quit)
            except Exception:
                pass
        self.destroy()


def main() -> None:
    lock_path = "/tmp/tailscale-gui.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Tailscale GUI is already running. Use the existing tray icon/window.")
        return

    start_minimized = "--tray" in sys.argv
    if start_minimized and not TRAY_SUPPORTED:
        print("Tray mode requested, but tray support is unavailable.")
        if TRAY_IMPORT_ERROR:
            print(f"Reason: {TRAY_IMPORT_ERROR}")
        print("Install dependencies and retry. On Debian/Ubuntu: sudo apt install python3-pystray")
    app = App(start_minimized=start_minimized)
    app.mainloop()


if __name__ == "__main__":
    main()
