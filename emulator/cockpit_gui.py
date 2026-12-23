"""Universal Ninebot 4.3-inch TFT High-DPI Cockpit Emulator GUI (QEMU RV32).

Supports loading any compatible Ninebot 4.3-inch (480x272 ArtInChip D13x) OTA .bin,
plus optional base stock OTA overlay for Safe-Slot / OS-only custom builds.
No proprietary firmware files are bundled or hardcoded.
"""
import ctypes
import hashlib
import math
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from . import qemu_board as qb
from .custom_theme import load_nbtheme

REPO_ROOT = Path(__file__).resolve().parent.parent
SNAP_DIR = REPO_ROOT / "snapshots"

if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

BG = "#0a0e16"
SURFACE = "#121926"
SURFACE_ALT = "#182233"
BORDER = "#223047"
BEZEL = "#06090f"
FG = "#edf2f7"
FG_DIM = "#8b9cb3"
FG_MUTED = "#5c6e85"
ACCENT = "#34d399"
ACCENT_BG = "#103b2e"
CYAN = "#38bdf8"
CYAN_BG = "#0f3044"
AMBER = "#f59e0b"
AMBER_BG = "#3b280c"
RED = "#f87171"
RED_BG = "#3f161b"

GEARS = [
    ("ECO", 0),
    ("助力", 3),
    ("X1", 4),
    ("X2", 5),
    ("D", 7),
    ("S", 8),
]

LAMPS = [
    ("tl", "左转", 0x02704E01, AMBER, AMBER_BG),   # N3_PROP_TURN_LEFT
    ("tr", "右转", 0x02784F01, AMBER, AMBER_BG),   # N3_PROP_TURN_RIGHT
    ("pos", "示宽", 0x01B03601, ACCENT, ACCENT_BG),  # lamp_pos
    ("low", "近光", 0x01702E01, ACCENT, ACCENT_BG),  # lamp_low
    ("hb", "远光", 0x01382701, CYAN, CYAN_BG),
    ("fog", "雾灯", 0x01D03A01, ACCENT, ACCENT_BG),  # lamp_fog
    ("pk", "驻车 P", 0x01A83501, AMBER, AMBER_BG),
    ("hot", "高温", 0x01402801, RED, RED_BG),
    ("flt", "故障灯", 0x00100201, RED, RED_BG),
]

INIT_VCU_PROPS = [
    (0x02584B01, 1),       # tcs_support
    (0x02504A01, 1),       # tcs_onoff
    (0x0800D102, 0x0000),  # screen_ctl_fun_bool2
    (0x00200401, 1),       # abs_support
    (0x00180301, 1),       # abs_onoff
    (0x0730C402, 0x4000),  # nb_ctl_bool4
    (0x01582B01, 0),       # is_part_energy
    (0x02A05401, 1),       # energy_recover
    (0x01E03C01, 1),       # seat_support
    (0x00300601, 0),       # disable_seat
    (0x00380701, 0),       # disable_side
    (0x02104201, 1),       # slope_support
    (0x02084101, 0),       # slope_onoff
    (0x0720C302, 0x0000),  # nb_ctl_bool2
    (0x00480901, 1),       # auto_shutdown_enable
    (0x08A0DA04, 0x000C),  # app_set_data
    (0x00A01401, 1),       # bt_speaker_install_status
    (0x02484901, 1),       # sound_wave_sw
    (0x04C89901, 0x31),    # sound_wave_level
    (0x03006001, 2),       # wifi_up
]


def rgb565_to_image(buf: bytes) -> Image.Image:
    return Image.frombytes("RGB", (480, 272), buf, "raw", "BGR;16")


class HandlebarController:
    """4-key handlebar controller supporting click, double-click, and long-press."""

    HOLD_MS = 620
    DOUBLE_MS = 240

    def __init__(self, root, on_key_spec, on_feedback):
        self.root = root
        self.on_key_spec = on_key_spec
        self.on_feedback = on_feedback
        self.down = None
        self.held = False
        self.pending = None
        self.up_at = 0.0
        self.hold_job = None
        self.click_job = None
        self.start_t = 0.0
        self.buttons = {}
        self.idle_styles = {}

    def register(self, key_name, widget, bg, fg):
        self.buttons[key_name] = widget
        self.idle_styles[key_name] = (bg, fg)
        widget.bind("<ButtonPress-1>", lambda e, k=key_name: self.press(k))
        widget.bind("<ButtonRelease-1>", lambda e, k=key_name: self.release(k))

    def _emit(self, key_name, gesture):
        zh_key = {"up": "上键", "down": "下键", "middle": "中键 OK", "right_rear": "右后自定义"}.get(key_name, key_name)
        zh_g = {"click": "短按", "double": "双击", "long": "长按"}.get(gesture, gesture)
        self.on_feedback(f"{zh_key} · {zh_g}")
        self.on_key_spec(f"{key_name}:{gesture}")

    def _flush_pending(self):
        if self.pending is not None:
            k = self.pending
            self.pending = None
            if self.click_job:
                self.root.after_cancel(self.click_job)
                self.click_job = None
            self._emit(k, "click")

    def press(self, key_name):
        if self.down is not None:
            return
        if self.pending is not None:
            if self.pending != key_name or (time.monotonic() - self.up_at) > self.DOUBLE_MS / 1000.0:
                self._flush_pending()
            elif self.click_job:
                self.root.after_cancel(self.click_job)
                self.click_job = None
        self.down = key_name
        self.held = False
        self.start_t = time.monotonic()
        if key_name in self.buttons:
            self.buttons[key_name].config(bg=ACCENT, fg="#06130e")
        self.hold_job = self.root.after(self.HOLD_MS, self._on_hold)

    def _on_hold(self):
        self.hold_job = None
        if self.down is None:
            return
        self._flush_pending()
        self.held = True
        self._emit(self.down, "long")

    def release(self, key_name):
        if self.down != key_name:
            return
        if self.hold_job:
            self.root.after_cancel(self.hold_job)
            self.hold_job = None
        if not self.held and (time.monotonic() - self.start_t) >= self.HOLD_MS / 1000.0:
            self._on_hold()
        self.down = None
        if key_name in self.buttons:
            bg, fg = self.idle_styles[key_name]
            self.buttons[key_name].config(bg=bg, fg=fg)
        if self.held:
            return
        if key_name == "right_rear":
            self._emit(key_name, "click")
            return
        if self.pending == key_name:
            self.pending = None
            self._emit(key_name, "double")
        else:
            self.pending = key_name
            self.up_at = time.monotonic()
            self.click_job = self.root.after(self.DOUBLE_MS, self._flush_pending)

    def cancel(self):
        for job in (self.hold_job, self.click_job):
            if job:
                self.root.after_cancel(job)
        self.hold_job = self.click_job = self.down = self.pending = None
        for k, w in self.buttons.items():
            bg, fg = self.idle_styles[k]
            w.config(bg=bg, fg=fg)


class CockpitApp:
    def __init__(self, root, initial_bin=None, base_ota=None, qemu_path=None, nbtheme=None):
        self.root = root
        self.root.title("Ninebot 4.3\" TFT 通用模拟器  ·  QEMU RV32")
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.resizable(False, False)

        self.qemu_path = Path(qemu_path).resolve() if qemu_path else None
        self.base_ota_path = Path(base_ota).resolve() if base_ota else None
        self.active_bin_path = Path(initial_bin).resolve() if initial_bin else None
        self.active_title = ""
        self.active_sha8 = ""
        self.custom_theme = None
        self.nbtheme_path = Path(nbtheme).resolve() if nbtheme else None

        self.cmd_q = queue.Queue()
        self.stop_evt = threading.Event()
        self.worker = None
        self.closing = False

        self.frame_lock = threading.Lock()
        self.latest_buf = None
        self.latest_meta = {}
        self.frame_seq = 0
        self.shown_seq = 0
        self.shown_buf = None
        self.guest_clock = (0, 0.0)
        self._hud_due = 0.0
        self.fps_frames = 0
        self.fps_t0 = time.monotonic()
        self.display_fps = 0.0
        self.boot_stage = "待机"
        self.last_error = ""

        self.scale = 1.5
        self.photo = None
        self._init_photo()

        self.telemetry_state = {"speed": 0, "power_watts": 0, "battery": 78, "remain_km": 68, "gear": 7}
        self.pending_tel = {}
        self.tel_flush_job = None
        self.lamp_state = {k: 0 for k, *_ in LAMPS}
        self.wifi_on = 1
        self.carplay_demo = False
        self.shift_demo_job = None
        self.shift_demo_idx = 0
        self.power_demo_job = None
        self.power_demo_phase = 0.0

        self._configure_ttk()
        self._build_ui()
        self._bind_keys()
        self.root.after(16, self._refresh_loop)

        if self.active_bin_path and self.active_bin_path.is_file():
            self.root.after(80, lambda: self.start_bin(self.active_bin_path))

    def _init_photo(self):
        w, h = int(480 * self.scale), int(272 * self.scale)
        self.photo = ImageTk.PhotoImage(Image.new("RGB", (w, h), (8, 12, 20)))

    def _configure_ttk(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Cockpit.Horizontal.TScale",
            background=SURFACE,
            troughcolor="#1e293b",
            sliderlength=16,
            borderwidth=0,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
        )

    def _card(self, parent, title=None, badge=None):
        outer = tk.Frame(parent, bg=BORDER, padx=1, pady=1)
        inner = tk.Frame(outer, bg=SURFACE, padx=14, pady=11)
        inner.pack(fill="both", expand=True)
        if title:
            hdr = tk.Frame(inner, bg=SURFACE)
            hdr.pack(fill="x", pady=(0, 8))
            tk.Label(hdr, text=title, bg=SURFACE, fg=FG, font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
            if badge:
                tk.Label(hdr, text=badge, bg=SURFACE, fg=FG_MUTED, font=("Consolas", 8)).pack(side="right")
        return outer, inner

    def _pill_btn(self, parent, text, cmd, bg=SURFACE_ALT, fg=FG, active_bg="#26354d", active_fg=ACCENT, font_size=9, padx=10, pady=5):
        return tk.Button(
            parent, text=text, command=cmd, bg=bg, fg=fg,
            activebackground=active_bg, activeforeground=active_fg,
            relief="flat", bd=0, cursor="hand2",
            font=("Microsoft YaHei UI", font_size), padx=padx, pady=pady,
        )

    def _build_ui(self):
        top = tk.Frame(self.root, bg=BG, padx=16, pady=10)
        top.pack(fill="x")

        brand = tk.Frame(top, bg=BG)
        brand.pack(side="left")
        tk.Label(brand, text="NINEBOT 4.3\"", bg=BG, fg=ACCENT, font=("Consolas", 13, "bold")).pack(side="left")
        tk.Label(brand, text="  /  通用仪表模拟器", bg=BG, fg=FG, font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
        tk.Label(brand, text="  ·  ArtInChip D13x RV32", bg=BG, fg=FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")

        fw_bar = tk.Frame(top, bg=BG)
        fw_bar.pack(side="right")

        self.btn_import = self._pill_btn(
            fw_bar, "打开固件 .bin…", self.import_bin,
            bg=ACCENT_BG, fg=ACCENT, active_bg="#185945", active_fg="white",
            font_size=9, padx=10, pady=4,
        )
        self.btn_import.pack(side="left", padx=2)

        self.btn_base = self._pill_btn(
            fw_bar, "基础原厂包(可选)", self.import_base_ota,
            bg=SURFACE_ALT, fg=FG_DIM, font_size=8, padx=8, pady=4,
        )
        self.btn_base.pack(side="left", padx=2)

        self.btn_theme = self._pill_btn(
            fw_bar, "主题: 默认", self.toggle_demo_theme,
            bg=SURFACE_ALT, fg=FG_DIM, font_size=8, padx=8, pady=4,
        )
        self.btn_theme.pack(side="left", padx=2)

        self.btn_wallpaper = self._pill_btn(
            fw_bar, "壁纸 .nbtheme…", self.import_nbtheme,
            bg=SURFACE_ALT, fg=FG_DIM, font_size=8, padx=8, pady=4,
        )
        self.btn_wallpaper.pack(side="left", padx=2)
        self.btn_wallpaper_clear = self._pill_btn(
            fw_bar, "✕", self.clear_nbtheme,
            bg=SURFACE_ALT, fg=FG_DIM, font_size=8, padx=5, pady=4,
        )
        self.btn_hot_push = self._pill_btn(
            fw_bar, "热推送…", self.hot_push_nbtheme,
            bg=SURFACE_ALT, fg=FG_DIM, font_size=8, padx=8, pady=4,
        )
        self.btn_hot_push.pack(side="left", padx=2)
        self._update_wallpaper_btn()

        tk.Frame(fw_bar, bg=BORDER, width=1, height=22).pack(side="left", padx=6)

        self.scale_btns = {}
        for sc, lbl in [(1.0, "1×"), (1.5, "1.5×"), (2.0, "2×")]:
            b = self._pill_btn(
                fw_bar, lbl, lambda s=sc: self.set_scale(s),
                bg=CYAN_BG if sc == self.scale else SURFACE_ALT,
                fg=CYAN if sc == self.scale else FG_DIM,
                font_size=8, padx=7, pady=4,
            )
            b.pack(side="left", padx=1)
            self.scale_btns[sc] = b

        tk.Frame(fw_bar, bg=BORDER, width=1, height=22).pack(side="left", padx=6)
        self._pill_btn(fw_bar, "重启", self.restart, bg=SURFACE_ALT, fg=FG, font_size=9, padx=8, pady=4).pack(side="left", padx=2)
        self._pill_btn(fw_bar, "停止", self.stop_emu, bg=RED_BG, fg=RED, active_bg="#5a1f27", active_fg="white", font_size=9, padx=8, pady=4).pack(side="left", padx=2)
        self._pill_btn(fw_bar, "截图", self.save_snapshot, bg=SURFACE_ALT, fg=CYAN, font_size=9, padx=8, pady=4).pack(side="left", padx=2)

        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=(0, 14))

        left_col = tk.Frame(body, bg=BG)
        left_col.pack(side="left", fill="y", padx=(0, 14))
        right_col = tk.Frame(body, bg=BG, width=360)
        right_col.pack(side="left", fill="both", expand=True)

        hud_outer, hud = self._card(left_col)
        hud_outer.pack(fill="x", pady=(0, 10))
        hud.configure(padx=12, pady=7)

        self.dot = tk.Canvas(hud, width=10, height=10, bg=SURFACE, highlightthickness=0)
        self.dot_id = self.dot.create_oval(1, 1, 9, 9, fill=AMBER, outline="")
        self.dot.pack(side="left", padx=(0, 8))

        self.hud_main = tk.Label(hud, text="请点击右上角「打开固件 .bin…」加载 4.3 寸固件", bg=SURFACE, fg=FG, font=("Microsoft YaHei UI", 9, "bold"))
        self.hud_main.pack(side="left")

        self.hud_metrics = tk.Label(hud, text="RT --×  |  -- FPS  |  T 0.0s", bg=SURFACE, fg=ACCENT, font=("Consolas", 9, "bold"))
        self.hud_metrics.pack(side="right")

        bezel_outer = tk.Frame(left_col, bg=BORDER, padx=1, pady=1)
        bezel_outer.pack()
        bezel = tk.Frame(bezel_outer, bg=BEZEL, padx=14, pady=14)
        bezel.pack()
        w, h = int(480 * self.scale), int(272 * self.scale)
        self.canvas = tk.Canvas(bezel, width=w, height=h, bg="black", highlightthickness=1, highlightbackground="#1c2738")
        self.canvas.pack()
        self.canvas_img = self.canvas.create_image(0, 0, anchor="nw", image=self.photo)

        pad_outer, pad_in = self._card(left_col, "车把四键操控", "↑ / ↓ / Enter / Space(C)")
        pad_outer.pack(fill="x", pady=(10, 0))

        self.key_feedback = tk.StringVar(value="支持短按 / 双击 / 长按（按住 0.6s）")
        self.hb = HandlebarController(self.root, self.send_key, self.key_feedback.set)

        key_row = tk.Frame(pad_in, bg=SURFACE)
        key_row.pack(fill="x")
        for kname, title, bg, fg in [
            ("up", "▲  上键", SURFACE_ALT, FG),
            ("middle", "●  中键 OK", "#1c2b3f", FG),
            ("down", "▼  下键", SURFACE_ALT, FG),
            ("right_rear", "★  右后自定义", ACCENT_BG, ACCENT),
        ]:
            lbl = tk.Label(
                key_row, text=title, bg=bg, fg=fg,
                font=("Microsoft YaHei UI", 9, "bold"), pady=8, cursor="hand2",
            )
            lbl.pack(side="left", expand=True, fill="x", padx=3)
            self.hb.register(kname, lbl, bg, fg)

        quick_row = tk.Frame(pad_in, bg=SURFACE)
        quick_row.pack(fill="x", pady=(7, 0))
        for title, spec in [
            ("中键长按 · 菜单/返回", "middle:long"),
            ("中键双击 · 快捷菜单", "middle:double"),
            ("右后短按 · 自定义", "right_rear:click"),
            ("右后长按 · 自定义", "right_rear:long"),
        ]:
            self._pill_btn(
                quick_row, title, lambda s=spec: self._quick_key(s),
                bg="#162030", fg=FG_DIM, font_size=8, padx=6, pady=4,
            ).pack(side="left", expand=True, fill="x", padx=2)

        demo_row = tk.Frame(pad_in, bg=SURFACE)
        demo_row.pack(fill="x", pady=(7, 0))
        self.btn_shift_demo = self._pill_btn(demo_row, "▶ 自动换挡演示", self.toggle_shift_demo, bg="#162030", fg=CYAN, font_size=8, padx=8, pady=4)
        self.btn_shift_demo.pack(side="left", expand=True, fill="x", padx=2)
        self.btn_power_demo = self._pill_btn(demo_row, "▶ 功率摆动演示", self.toggle_power_demo, bg="#162030", fg=CYAN, font_size=8, padx=8, pady=4)
        self.btn_power_demo.pack(side="left", expand=True, fill="x", padx=2)
        self.btn_carplay = self._pill_btn(demo_row, "▶ 模拟投屏信号", self.toggle_carplay_demo, bg="#162030", fg=ACCENT, font_size=8, padx=8, pady=4)
        self.btn_carplay.pack(side="left", expand=True, fill="x", padx=2)

        fb_row = tk.Frame(pad_in, bg=SURFACE)
        fb_row.pack(fill="x", pady=(6, 0))
        tk.Label(fb_row, textvariable=self.key_feedback, bg=SURFACE, fg=ACCENT, font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.note_lbl = tk.Label(fb_row, text="offline QEMU · no firmware bundled", bg=SURFACE, fg=FG_MUTED, font=("Consolas", 8))
        self.note_lbl.pack(side="right")

        tel_outer, tel_in = self._card(right_col, "01 · 车辆行驶遥测", "实时节拍注入")
        tel_outer.pack(fill="x", pady=(0, 10))
        self.sliders = {}
        slider_specs = [
            ("speed", "车速", 0, 199, 0, "km/h"),
            ("power_watts", "实时功率", -1500, 4500, 0, "W"),
            ("battery", "电池电量", 0, 100, 78, "%"),
            ("remain_km", "表显续航", 0, 999, 68, "km"),
        ]
        for key, title, lo, hi, init_val, unit in slider_specs:
            row = tk.Frame(tel_in, bg=SURFACE)
            row.pack(fill="x", pady=3)
            hdr = tk.Frame(row, bg=SURFACE)
            hdr.pack(fill="x")
            tk.Label(hdr, text=title, bg=SURFACE, fg=FG_DIM, font=("Microsoft YaHei UI", 8)).pack(side="left")
            val_lbl = tk.Label(hdr, text=f"{init_val} {unit}", bg=SURFACE, fg=FG, font=("Consolas", 9, "bold"))
            val_lbl.pack(side="right")
            var = tk.DoubleVar(value=init_val)
            sc = ttk.Scale(
                row, from_=lo, to=hi, orient="horizontal", variable=var,
                style="Cockpit.Horizontal.TScale",
                command=lambda v, k=key, u=unit, l=val_lbl: self._on_slider(k, v, u, l),
            )
            sc.pack(fill="x", pady=(2, 0))
            self.sliders[key] = (var, sc, unit, val_lbl)

        preset_row = tk.Frame(tel_in, bg=SURFACE)
        preset_row.pack(fill="x", pady=(6, 0))
        for label, spd, pwr in [("驻车 0", 0, 0), ("市区 35", 35, 1100), ("高速 68", 68, 3400), ("回馈 -600W", 45, -600)]:
            self._pill_btn(
                preset_row, label, lambda s=spd, p=pwr: self._apply_preset(s, p),
                bg=SURFACE_ALT, fg=FG_DIM, font_size=8, padx=5, pady=4,
            ).pack(side="left", expand=True, fill="x", padx=2)

        gear_outer, gear_in = self._card(right_col, "02 · 骑行档位", "GEAR_STATE")
        gear_outer.pack(fill="x", pady=(0, 10))
        gear_row = tk.Frame(gear_in, bg=SURFACE)
        gear_row.pack(fill="x")
        self.gear_btns = {}
        for name, code in GEARS:
            active = code == self.telemetry_state["gear"]
            b = self._pill_btn(
                gear_row, name, lambda c=code: self.set_gear(c),
                bg=ACCENT_BG if active else SURFACE_ALT,
                fg=ACCENT if active else FG,
                font_size=9, padx=6, pady=6,
            )
            b.pack(side="left", expand=True, fill="x", padx=2)
            self.gear_btns[code] = b

        lamp_outer, lamp_in = self._card(right_col, "03 · 原厂指示灯与总线", "EXCHANGED_DATA")
        lamp_outer.pack(fill="x", pady=(0, 10))
        self.lamp_btns = {}
        r1 = tk.Frame(lamp_in, bg=SURFACE)
        r1.pack(fill="x", pady=2)
        r2 = tk.Frame(lamp_in, bg=SURFACE)
        r2.pack(fill="x", pady=2)
        for idx, (key, title, prop_id, on_fg, on_bg) in enumerate(LAMPS):
            parent = r1 if idx < 5 else r2
            b = self._pill_btn(
                parent, title,
                lambda k=key, p=prop_id, fg=on_fg, bg=on_bg: self.toggle_lamp(k, p, fg, bg),
                bg=SURFACE_ALT, fg=FG_DIM, font_size=8, padx=6, pady=5,
            )
            b.pack(side="left", expand=True, fill="x", padx=2)
            self.lamp_btns[key] = b

        self.wifi_btn = self._pill_btn(r2, "Wi-Fi 开", self.toggle_wifi, bg=CYAN_BG, fg=CYAN, font_size=8, padx=6, pady=5)
        self.wifi_btn.pack(side="left", expand=True, fill="x", padx=2)

        tip_outer, tip_in = self._card(right_col, "04 · 通用 4.3 寸说明", "AUTO-RESOLVE")
        tip_outer.pack(fill="both", expand=True)
        for line in [
            "• 自动识别各版本九号 4.3 寸 (480×272 D13x RV32) OTA 固件与分区。",
            "• 仅含 OS 分区的增量/Safe-Slot 固件，可先选「基础原厂包」补全资源。",
            "• 内置纯 Python RV32I 加速桩，无需 GCC；快捷键 ↑/↓/Enter/Space。",
            "• 本工具仅用于 PC 离线模拟，不包含任何原厂固件文件。",
        ]:
            tk.Label(tip_in, text=line, bg=SURFACE, fg=FG_DIM, font=("Microsoft YaHei UI", 8), justify="left", anchor="w", wraplength=325).pack(fill="x", pady=1)

    def _bind_keys(self):
        mapping = [("Up", "up"), ("Down", "down"), ("Return", "middle"), ("space", "right_rear"), ("c", "right_rear"), ("C", "right_rear")]
        for sym, kname in mapping:
            self.root.bind(f"<KeyPress-{sym}>", lambda e, k=kname: self.hb.press(k))
            self.root.bind(f"<KeyRelease-{sym}>", lambda e, k=kname: self.hb.release(k))
        self.root.bind("<FocusOut>", lambda e: self.hb.cancel() if e.widget == self.root else None)

    def _on_slider(self, key, raw_val, unit, label):
        val = int(round(float(raw_val)))
        label.config(text=f"{val} {unit}")
        if self.telemetry_state.get(key) == val:
            return
        self.telemetry_state[key] = val
        self.pending_tel[key] = val
        if self.tel_flush_job is None:
            self.tel_flush_job = self.root.after(45, self._flush_telemetry)

    def _flush_telemetry(self):
        self.tel_flush_job = None
        if self.pending_tel:
            payload = dict(self.pending_tel)
            self.pending_tel.clear()
            self.cmd_q.put(("telemetry", payload))

    def _apply_preset(self, speed, power_watts):
        for key, val in (("speed", speed), ("power_watts", power_watts)):
            var, _, unit, lbl = self.sliders[key]
            var.set(val)
            lbl.config(text=f"{val} {unit}")
            self.telemetry_state[key] = val
        self.cmd_q.put(("telemetry", {"speed": speed, "power_watts": power_watts}))

    def set_gear(self, code):
        self.telemetry_state["gear"] = code
        for c, b in self.gear_btns.items():
            b.config(bg=ACCENT_BG if c == code else SURFACE_ALT, fg=ACCENT if c == code else FG)
        self.cmd_q.put(("telemetry", {"gear": code}))

    def toggle_lamp(self, key, prop_id, on_fg, on_bg):
        val = 0 if self.lamp_state[key] else 1
        self.lamp_state[key] = val
        self.lamp_btns[key].config(bg=on_bg if val else SURFACE_ALT, fg=on_fg if val else FG_DIM)
        self.cmd_q.put(("prop", prop_id, val))

    def toggle_wifi(self):
        self.wifi_on = 0 if self.wifi_on else 1
        self.wifi_btn.config(
            text="Wi-Fi 开" if self.wifi_on else "Wi-Fi 断",
            bg=CYAN_BG if self.wifi_on else SURFACE_ALT,
            fg=CYAN if self.wifi_on else FG_DIM,
        )
        self.cmd_q.put(("prop", 0x03006001, 2 if self.wifi_on else 0))

    def send_key(self, spec):
        self.cmd_q.put(("key", spec))

    def _quick_key(self, spec):
        self.key_feedback.set(f"快捷触发 · {spec}")
        self.send_key(spec)

    def toggle_shift_demo(self):
        if self.shift_demo_job is not None:
            self.root.after_cancel(self.shift_demo_job)
            self.shift_demo_job = None
            self.btn_shift_demo.config(text="▶ 自动换挡演示", bg="#162030", fg=CYAN)
            return
        self.btn_shift_demo.config(text="■ 停止换挡演示", bg=CYAN_BG, fg=CYAN)
        self._step_shift_demo()

    def _step_shift_demo(self):
        _, code = GEARS[self.shift_demo_idx % len(GEARS)]
        self.shift_demo_idx += 1
        self.set_gear(code)
        self.shift_demo_job = self.root.after(1150, self._step_shift_demo)

    def toggle_power_demo(self):
        if self.power_demo_job is not None:
            self.root.after_cancel(self.power_demo_job)
            self.power_demo_job = None
            self.btn_power_demo.config(text="▶ 功率摆动演示", bg="#162030", fg=CYAN)
            return
        self.btn_power_demo.config(text="■ 停止功率摆动", bg=CYAN_BG, fg=CYAN)
        self._step_power_demo()

    def _step_power_demo(self):
        self.power_demo_phase += 0.25
        pwr = int(1500 + 2300 * math.sin(self.power_demo_phase))
        var, _, unit, lbl = self.sliders["power_watts"]
        var.set(pwr)
        lbl.config(text=f"{pwr} {unit}")
        self.telemetry_state["power_watts"] = pwr
        self.cmd_q.put(("telemetry", {"power_watts": pwr}))
        self.power_demo_job = self.root.after(180, self._step_power_demo)

    def toggle_carplay_demo(self):
        self.carplay_demo = not self.carplay_demo
        self.btn_carplay.config(
            text="■ 关闭模拟投屏" if self.carplay_demo else "▶ 模拟投屏信号",
            bg=ACCENT_BG if self.carplay_demo else "#162030",
            fg=ACCENT,
        )
        self.cmd_q.put(("telemetry", {
            "bt_navi": int(self.carplay_demo),
            "navi_frame_ready": int(self.carplay_demo),
            "carwithin_frame": True if self.carplay_demo else None,
        }))

    def toggle_demo_theme(self):
        self.custom_theme = None if self.custom_theme == "demo" else "demo"
        self.btn_theme.config(
            text="主题: 赛博蓝" if self.custom_theme else "主题: 默认",
            bg=CYAN_BG if self.custom_theme else SURFACE_ALT,
            fg=CYAN if self.custom_theme else FG_DIM,
        )
        if self.active_bin_path and self.active_bin_path.is_file():
            self.restart()

    def set_scale(self, sc):
        if sc == self.scale:
            return
        self.scale = sc
        for s, b in self.scale_btns.items():
            b.config(bg=CYAN_BG if s == sc else SURFACE_ALT, fg=CYAN if s == sc else FG_DIM)
        w, h = int(480 * sc), int(272 * sc)
        self.canvas.config(width=w, height=h)
        self._init_photo()
        self.canvas.itemconfig(self.canvas_img, image=self.photo)
        self.shown_seq = -1
        self.shown_buf = None

    def stop_emu(self):
        self.stop_evt.set()
        if self.worker and self.worker.is_alive():
            self.worker.join(timeout=2.5)
        self.worker = None
        self.boot_stage = "已停止"
        self.dot.itemconfig(self.dot_id, fill=RED)
        self.hud_main.config(text="已停止 · 显示最后一帧")

    def restart(self):
        if self.active_bin_path and self.active_bin_path.is_file():
            self.start_bin(self.active_bin_path)

    def import_bin(self):
        chosen = filedialog.askopenfilename(
            parent=self.root,
            title="选择九号 4.3 寸 TFT 固件 (.bin / .itb)",
            filetypes=[("Ninebot 4.3\" 固件", "*.bin *.itb *.fit"), ("所有文件", "*.*")],
        )
        if chosen:
            self.start_bin(Path(chosen))

    def import_base_ota(self):
        chosen = filedialog.askopenfilename(
            parent=self.root,
            title="选择完整原厂 4.3 寸 OTA 包（为增量/Safe-Slot 固件提供 /data 资源）",
            filetypes=[("Ninebot 完整 OTA", "*.bin"), ("所有文件", "*.*")],
        )
        if chosen:
            self.base_ota_path = Path(chosen).resolve()
            self.btn_base.config(text=f"基础包: {self.base_ota_path.name[:14]}", bg=AMBER_BG, fg=AMBER)
            if self.active_bin_path and self.active_bin_path.is_file():
                self.restart()

    def import_nbtheme(self):
        chosen = filedialog.askopenfilename(
            parent=self.root,
            title="选择壁纸 / 主题包（.nbtheme 或 active.rfs，挂载到 /data/themes/active.rfs）",
            filetypes=[("Ninebot 主题包", "*.nbtheme *.rfs"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        try:
            load_nbtheme(chosen)
        except Exception as exc:
            messagebox.showerror("壁纸无效", str(exc), parent=self.root)
            return
        self.nbtheme_path = Path(chosen).resolve()
        self._update_wallpaper_btn()
        self.restart()

    def hot_push_nbtheme(self):
        """Push another theme over the live one without rebooting (like the phone app's Wi-Fi push)."""
        if self.nbtheme_path is None:
            messagebox.showinfo("热推送", "请先用「壁纸 .nbtheme…」加载一个开机主题，再热推送另一个主题。", parent=self.root)
            return
        chosen = filedialog.askopenfilename(
            parent=self.root,
            title="热推送主题（模拟 App 无线推送：不重启，复用当前主题的 LVGL 对象）",
            filetypes=[("Ninebot 主题包", "*.nbtheme *.rfs"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        try:
            load_nbtheme(chosen)
        except Exception as exc:
            messagebox.showerror("主题无效", str(exc), parent=self.root)
            return
        self.cmd_q.put(("hot_theme", str(Path(chosen).resolve())))
        self.note_lbl.config(text=f"已热推送 {Path(chosen).name}（未重启）")

    def clear_nbtheme(self):
        if self.nbtheme_path is None:
            return
        self.nbtheme_path = None
        self._update_wallpaper_btn()
        self.restart()

    def _update_wallpaper_btn(self):
        if self.nbtheme_path:
            self.btn_wallpaper.config(text=f"壁纸: {self.nbtheme_path.stem[:14]}", bg=CYAN_BG, fg=CYAN)
            self.btn_wallpaper_clear.pack(side="left", after=self.btn_wallpaper, padx=(0, 2))
        else:
            self.btn_wallpaper.config(text="壁纸 .nbtheme…", bg=SURFACE_ALT, fg=FG_DIM)
            self.btn_wallpaper_clear.pack_forget()

    def start_bin(self, ota_path: Path):
        ota_path = Path(ota_path).resolve()
        if not ota_path.is_file():
            self.last_error = f"未找到固件文件: {ota_path.name}"
            return
        self.stop_emu()
        self.active_bin_path = ota_path
        self.active_title = ota_path.name
        try:
            self.active_sha8 = hashlib.sha256(ota_path.read_bytes()).hexdigest()[:8]
        except Exception:
            self.active_sha8 = "????????"

        self.stop_evt = threading.Event()
        self.cmd_q = queue.Queue()
        stop, commands = self.stop_evt, self.cmd_q
        self.guest_clock = (0, 0.0)
        with self.frame_lock:
            self.latest_buf, self.latest_meta = None, {}
            self.frame_seq = self.shown_seq = 0
            self.shown_buf = None
        self.last_error = ""
        self.boot_stage = "正在解析固件符号与启动 QEMU…"
        self.fps_frames = 0
        self.fps_t0 = time.monotonic()
        self.display_fps = 0.0
        self.dot.itemconfig(self.dot_id, fill=AMBER)
        self.hud_main.config(text=f"{self.active_title} [{self.active_sha8}] · 启动中…")

        for pid, val in INIT_VCU_PROPS:
            commands.put(("prop", pid, val))
        init_tel = dict(self.telemetry_state, tcs_onoff=1, bt_navi=0, navi_frame_ready=0, bt_ble=0)

        def on_clock(tick, speed):
            if not stop.is_set():
                self.guest_clock = (tick, speed)

        def on_stage(stage):
            stage_map = {
                "rtos_startup": "RT-Thread 启动",
                "lv_disp_buffers": "显示缓冲就绪",
                "lvgl_main_loop": "LVGL 就绪 · 运行开机动画",
                "lvgl_flush": "实时运行中",
            }
            if not stop.is_set() and stage in stage_map:
                self.boot_stage = stage_map[stage]

        def on_frame(buf, fmeta):
            with self.frame_lock:
                if stop.is_set():
                    return
                self.latest_buf = buf
                self.latest_meta = fmeta
                self.frame_seq += 1

        def work():
            try:
                res = qb.run(
                    ota_path=ota_path,
                    base_ota_path=self.base_ota_path,
                    qemu_path=self.qemu_path,
                    tick_limit=0,
                    power_on=True,
                    custom_theme=self.custom_theme,
                    nbtheme=self.nbtheme_path,
                    fast_idle=True,
                    realtime=True,
                    live_preview=True,
                    on_clock=on_clock,
                    on_stage=on_stage,
                    on_frame=on_frame,
                    command_queue=commands,
                    stop_event=stop,
                    telemetry=init_tel,
                )
                if not stop.is_set():
                    self.last_error = f"QEMU 退出: {res.get('stop')}"
            except Exception as exc:
                if not stop.is_set():
                    self.last_error = f"{type(exc).__name__}: {str(exc)[:80]}"

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _refresh_loop(self):
        if self.closing:
            return
        buf = None
        with self.frame_lock:
            if self.latest_buf is not None and self.frame_seq != self.shown_seq:
                buf = self.latest_buf
                self.shown_seq = self.frame_seq
        if buf is not None and buf != self.shown_buf:
            self.shown_buf = buf
            im = rgb565_to_image(buf)
            if self.scale != 1.0:
                w, h = int(480 * self.scale), int(272 * self.scale)
                im = im.resize((w, h), Image.NEAREST if self.scale == 2.0 else Image.BILINEAR)
            self.photo.paste(im)
            self.fps_frames += 1

        now = time.monotonic()
        dt = now - self.fps_t0
        if dt >= 0.5:
            self.display_fps = self.fps_frames / dt
            self.fps_frames = 0
            self.fps_t0 = now

        self.root.after(4, self._refresh_loop)
        if now < self._hud_due:
            return
        self._hud_due = now + 0.1
        if self.last_error:
            self.dot.itemconfig(self.dot_id, fill=RED)
            self.hud_main.config(text=self.last_error)
        elif self.worker and self.worker.is_alive():
            tick, sim_speed = self.guest_clock
            is_rt = 0.95 <= sim_speed <= 1.05
            self.dot.itemconfig(self.dot_id, fill=ACCENT if is_rt else AMBER)
            self.hud_main.config(text=f"{self.active_title} [{self.active_sha8}] · {self.boot_stage}")
            self.hud_metrics.config(
                text=f"RT {sim_speed:.2f}×  |  {self.display_fps:4.1f} FPS  |  T {tick / 1000.0:6.1f}s",
                fg=ACCENT if is_rt else AMBER,
            )

    def save_snapshot(self):
        with self.frame_lock:
            buf = self.latest_buf
        if not buf:
            self.note_lbl.config(text="暂无可保存画面")
            return
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        out_png = SNAP_DIR / f"tft43-{int(time.time())}.png"
        rgb565_to_image(buf).save(out_png)
        sha = hashlib.sha256(buf).hexdigest()[:12]
        self.note_lbl.config(text=f"已保存 snapshots/{out_png.name} ({sha})")

    def close(self):
        self.closing = True
        for job in (self.shift_demo_job, self.power_demo_job, self.tel_flush_job):
            if job:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        self.stop_emu()
        self.root.destroy()


def launch_gui(initial_bin=None, base_ota=None, qemu_path=None, nbtheme=None):
    root = tk.Tk()
    CockpitApp(root, initial_bin=initial_bin, base_ota=base_ota, qemu_path=qemu_path, nbtheme=nbtheme)
    root.mainloop()
