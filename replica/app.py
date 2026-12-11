# -*- coding: utf-8 -*-
"""
无限投屏 (QuickMirror)
基于官方开源 scrcpy (Apache-2.0) + ADB 实现 Android 设备投屏与控制
单文件桌面应用
"""
import os
import sys
import re
import json
import time
import queue
import socket
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import tkinter as tk
from tkinter import ttk, messagebox, filedialog, scrolledtext

APP_NAME = "Infinite Screen Casting"
APP_TITLE = "Infinite Screen Casting"
APP_VERSION = "6.0.0.2"

# ---------------------------------------------------------------- 路径工具
def is_frozen():
    return getattr(sys, "frozen", False)


def app_dir():
    """返回运行时根目录（单文件模式下为 _MEIPASS，源码模式下为脚本目录）"""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parent


def user_dir():
    """存放截图、日志、配置的用户目录"""
    if is_frozen():
        d = Path(sys.executable).parent / "QuickMirror_Data"
    else:
        d = Path(__file__).resolve().parent / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


RUNTIME_DIR = app_dir() / "assets" / "runtime" / "scrcpy-win64-v5.0.1"
ADB_EXE = RUNTIME_DIR / "adb.exe"
SCRCPY_EXE = RUNTIME_DIR / "scrcpy.exe"
ICON_PATH = app_dir() / "assets" / "app_icon.ico"
ICON_PNG_PATH = app_dir() / "assets" / "app_icon.png"
BADGE_PATH = app_dir() / "assets" / "runtime_badge.png"
CONFIG_FILE = user_dir() / "config.json"
SHOTS_DIR = user_dir() / "screenshots"
SHOTS_DIR.mkdir(parents=True, exist_ok=True)


def no_window_flags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run_cmd(args, timeout=20, text=True):
    """执行命令并返回 (returncode, stdout+stderr)"""
    try:
        p = subprocess.run(
            [str(a) for a in args],
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            timeout=timeout,
            creationflags=no_window_flags(),
        )
        out = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
        return p.returncode, out.strip()
    except subprocess.TimeoutExpired:
        return -1, "命令超时"
    except FileNotFoundError as e:
        return -1, f"找不到可执行文件: {e}"
    except Exception as e:
        return -1, str(e)


def adb(args, serial=None, timeout=20):
    cmd = [str(ADB_EXE)]
    if serial:
        cmd += ["-s", serial]
    cmd += [str(a) for a in args]
    return run_cmd(cmd, timeout=timeout)


def shell_quote(value):
    """将路径转义为 Android sh 可安全使用的单引号参数。"""
    text = str(value).replace("'", "'\\''")
    return f"'{text}'"


def remote_join(base, *parts):
    """拼接 Android 路径，避免产生重复斜杠。"""
    result = str(base).rstrip("/") or "/"
    for part in parts:
        result = result.rstrip("/") + "/" + str(part).lstrip("/")
    return result


def cancelable_cmd(args, cancel_event, timeout=300):
    """可取消、带超时的命令执行；输出从 stdout/stderr 合并。"""
    cmd = [str(a) for a in args]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=no_window_flags(),
        )
    except Exception as e:
        return -1, str(e), None
    chunks = []
    started = time.monotonic()

    def drain(stream):
        while True:
            line = stream.readline()
            if not line:
                break
            chunks.append(line)

    readers = [threading.Thread(target=drain, args=(s,), daemon=True)
               for s in (proc.stdout, proc.stderr) if s is not None]
    for reader in readers:
        reader.start()
    while proc.poll() is None:
        if cancel_event.is_set():
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            for reader in readers:
                reader.join(timeout=2)
            return -2, "传输已取消", proc
        if timeout and time.monotonic() - started > timeout:
            proc.kill()
            for reader in readers:
                reader.join(timeout=2)
            return -1, f"命令超时（{timeout} 秒）", proc
        time.sleep(0.1)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    for reader in readers:
        reader.join(timeout=2)
    return proc.returncode, "".join(chunks).strip(), proc


def adb_cancelable(args, serial, cancel_event, timeout=300):
    cmd = [str(ADB_EXE)]
    if serial:
        cmd += ["-s", serial]
    cmd += [str(a) for a in args]
    return cancelable_cmd(cmd, cancel_event, timeout=timeout)


def get_device_resolution(serial, timeout=5):
    """读取设备显示分辨率，失败时使用常见的 1080x2400。"""
    try:
        code, out = adb(["shell", "wm", "size"], serial=serial, timeout=timeout)
        matches = re.findall(r"(\d{3,5})x(\d{3,5})", out)
        if code == 0 and matches:
            width, height = map(int, matches[-1])
            if width > 0 and height > 0:
                return width, height
    except Exception:
        pass
    return 1080, 2400


# ---------------------------------------------------------------- 局域网扫描
def get_local_ip():
    """获取本机在局域网中的 IP 地址"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "192.168.1.100"


def probe_port(ip, port=5555, timeout=0.35):
    """探测单个 IP 的 ADB 端口是否开放"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex((ip, port)) == 0
    except Exception:
        return False


def scan_wifi_devices(port=5555, subnet_prefix=None, progress_cb=None):
    """扫描局域网内开放 ADB TCP 端口的设备
    返回开放端口的 IP 列表
    """
    local = get_local_ip()
    prefix = subnet_prefix or ".".join(local.split(".")[:3])
    candidates = [f"{prefix}.{i}" for i in range(1, 255) if f"{prefix}.{i}" != local]
    found = []
    done = 0
    total = len(candidates)
    with ThreadPoolExecutor(max_workers=48) as ex:
        futures = {ex.submit(probe_port, ip, port): ip for ip in candidates}
        for fut in as_completed(futures):
            ip = futures[fut]
            done += 1
            try:
                if fut.result():
                    found.append(ip)
            except Exception:
                pass
            if progress_cb and done % 16 == 0:
                progress_cb(done, total)
    if progress_cb:
        progress_cb(total, total)
    return sorted(found)


# ---------------------------------------------------------------- 配置
DEFAULT_CONFIG = {
    "max_size": "1080",
    "bitrate": "4M",
    "fps": "30",
    "audio": False,
    "always_on_top": False,
    "turn_screen_off": False,
    "show_touches": False,
    "fullscreen": False,
    "wireless_port": "5555",
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        if CONFIG_FILE.exists():
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------- 主题色
# 紧凑深蓝配色：统一蓝色层次，适合长时间投屏操作
BG      = "#0b1625"   # 主背景（深海军蓝）
PANEL   = "#101f33"   # 侧栏 / 顶栏 / 状态栏
PANEL2  = "#182c46"   # 输入框 / 次级控件
CARD    = "#12263d"   # 卡片表面
CARD_HI = "#1b3452"   # 卡片 hover
LINE    = "#294766"   # 描边 / 分隔线
FG      = "#edf5ff"   # 主文字
FG_DIM  = "#a6bdd8"   # 次要文字
FG_MUTE = "#718ba9"   # 弱化文字
ACCENT      = "#4c9aff"   # 主强调蓝
ACCENT_DARK = "#347feb"
ACCENT_SOFT = "#1c3d66"   # 选中态底色
SUCCESS = "#4ac98a"
DANGER  = "#f0685f"
WARN    = "#e3b341"
SEL     = ACCENT_SOFT

FONT = "Microsoft YaHei UI"
MONO = "Cascadia Mono"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.devices = []
        self.selected = None
        self.mirror_proc = None
        self.msg_queue = queue.Queue()
        self.refreshing = False
        self.transfer_cancel = threading.Event()
        self.transfer_proc = None
        self.title(f"{APP_TITLE} {APP_VERSION}")
        # 紧凑布局：默认 900x610，小屏自动缩小并居中
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(900, max(800, int(sw * 0.70)))
        h = min(610, max(540, int(sh * 0.76)))
        self.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2)}")
        self.minsize(800, 540)
        self.configure(bg=BG)
        try:
            if ICON_PATH.exists():
                self.iconbitmap(default=str(ICON_PATH))
            # Windows 下 iconbitmap 可能仍显示缓存/默认图标，PNG 方式可稳定刷新标题栏。
            if ICON_PNG_PATH.exists():
                self._icon_image = tk.PhotoImage(file=str(ICON_PNG_PATH))
                self.iconphoto(True, self._icon_image)
        except Exception:
            pass
        self._build_style()
        self._build_ui()
        self.after(100, self._poll_queue)
        self.after(300, self.refresh_devices)
        self.after(2500, self._auto_refresh)  # USB 热插拔自动检测
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def _auto_refresh(self):
        """后台轮询 adb 设备列表，仅在设备集合变化时刷新 UI（避免频繁闪烁）"""
        if not self.refreshing:
            def worker():
                try:
                    code, out = adb(["devices", "-l"], timeout=8)
                    serials = tuple(sorted(
                        ln.split()[0] for ln in out.splitlines()
                        if ln.strip() and not ln.lower().startswith("list of devices")
                        and not ln.strip().startswith("*")
                    ))
                except Exception:
                    return
                self.msg_queue.put(("auto_scan", serials))
            threading.Thread(target=worker, daemon=True).start()
        self.after(2500, self._auto_refresh)

    # ------------------------------------------------------------ 样式
    def _build_style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, font=(FONT, 9))
        st.configure("TFrame", background=BG)
        st.configure("Panel.TFrame", background=PANEL)
        st.configure("Card.TFrame", background=CARD)
        st.configure("Soft.TFrame", background=PANEL2)
        st.configure("TLabel", background=BG, foreground=FG, font=(FONT, 9))
        st.configure("Panel.TLabel", background=PANEL, foreground=FG, font=(FONT, 9))
        st.configure("Card.TLabel", background=CARD, foreground=FG, font=(FONT, 9))
        st.configure("CardDim.TLabel", background=CARD, foreground=FG_DIM, font=(FONT, 9))
        st.configure("Dim.TLabel", background=BG, foreground=FG_DIM, font=(FONT, 9))
        st.configure("Mute.TLabel", background=BG, foreground=FG_MUTE, font=(FONT, 8))
        st.configure("Title.TLabel", background=BG, foreground=FG, font=(FONT, 15, "bold"))
        st.configure("H.TLabel", background=BG, foreground=FG, font=(FONT, 11, "bold"))
        # 紧凑按钮：缩小内边距，保留清晰的悬停反馈
        st.configure("TButton", background=PANEL2, foreground=FG, font=(FONT, 9),
                     borderwidth=0, padding=(8, 5), relief="flat")
        st.map("TButton", background=[("active", CARD_HI), ("disabled", PANEL)],
               foreground=[("disabled", FG_MUTE)])
        # 主按钮：品牌蓝 + 悬停加深
        st.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                     font=(FONT, 9, "bold"), padding=(10, 6), borderwidth=0)
        st.map("Accent.TButton", background=[("active", ACCENT_DARK), ("disabled", "#3a3f49")],
               foreground=[("disabled", FG_MUTE)])
        st.configure("Danger.TButton", background=DANGER, foreground="#ffffff",
                     font=(FONT, 9, "bold"), padding=(10, 6), borderwidth=0)
        st.map("Danger.TButton", background=[("active", "#d95850"), ("disabled", "#3a3f49")])
        # 标签页：选中项用更醒目的背景 + 底部强调线（clam 下用底色模拟）
        st.configure("TNotebook", background=BG, borderwidth=0)
        st.configure("TNotebook.Tab", background=PANEL, foreground=FG_DIM,
                     font=(FONT, 9), padding=(12, 6), borderwidth=0)
        st.map("TNotebook.Tab", background=[("selected", ACCENT_SOFT)],
               foreground=[("selected", ACCENT), ("active", FG)])
        st.configure("TCheckbutton", background=CARD, foreground=FG, font=(FONT, 9))
        st.map("TCheckbutton", background=[("active", CARD)],
               indicatorcolor=[("selected", ACCENT), ("!selected", PANEL2)])
        st.configure("TEntry", fieldbackground=PANEL2, foreground=FG,
                     insertcolor=FG, bordercolor=LINE, padding=4)
        st.map("TEntry", bordercolor=[("focus", ACCENT)])
        st.configure("TCombobox", fieldbackground=PANEL2, foreground=FG,
                     background=PANEL2, bordercolor=LINE, padding=4,
                     arrowcolor=FG_DIM, selectbackground=ACCENT, selectforeground="#ffffff")
        st.map("TCombobox", bordercolor=[("focus", ACCENT)],
               fieldbackground=[("readonly", PANEL2), ("disabled", PANEL)],
               foreground=[("readonly", FG)])
        self.option_add("*TCombobox.fieldBackground", PANEL2)
        self.option_add("*TCombobox*Listbox.background", PANEL2)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        st.configure("Vertical.TScrollbar", background=PANEL2, troughcolor=BG,
                     bordercolor=BG, arrowcolor=FG_DIM)

    # ------------------------------------------------------------ 界面
    def _build_ui(self):
        # 顶部标题栏
        top = ttk.Frame(self, style="Panel.TFrame", height=46)
        top.pack(fill="x", side="top")
        top.pack_propagate(False)
        # 品牌标识：按参考程序还原 18px 窄长六边形运行时图标
        if BADGE_PATH.exists():
            self._badge_image = tk.PhotoImage(file=str(BADGE_PATH))
            badge = tk.Label(top, image=self._badge_image, bg=PANEL, borderwidth=0)
        else:
            badge = tk.Canvas(top, width=30, height=30, bg=PANEL, highlightthickness=0)
        badge.pack(side="left", padx=(10, 7))
        tk.Label(top, text=APP_TITLE, bg=PANEL, fg=FG, font=(FONT, 13, "bold")).pack(side="left")
        tk.Label(top, text=APP_VERSION, bg=PANEL, fg=FG_MUTE, font=(FONT, 8)).pack(side="left", padx=(8, 0))

        right = ttk.Frame(top, style="Panel.TFrame")
        right.pack(side="right", padx=10)
        # 在线状态指示
        self.top_status_var = tk.StringVar(value="就绪")
        self.top_dot = tk.Canvas(right, width=10, height=10, bg=PANEL, highlightthickness=0)
        self.top_dot.pack(side="left", padx=(0, 6))
        self.dot_id = self.top_dot.create_oval(1, 1, 9, 9, fill=FG_MUTE, outline="")
        tk.Label(right, textvariable=self.top_status_var, bg=PANEL, fg=FG_DIM,
                 font=(FONT, 8), width=20, anchor="e").pack(side="left", padx=(0, 8))
        ttk.Button(right, text="关于", command=self.show_about, width=5).pack(side="left", padx=2)
        ttk.Button(right, text="退出", command=self.on_close, width=5).pack(side="left", padx=2)
        # 顶栏底部细分隔线
        sep = tk.Frame(self, bg=LINE, height=1)
        sep.pack(fill="x", side="top")

        # 主体
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)

        # 左侧设备面板
        left = ttk.Frame(body, style="Panel.TFrame", width=238)
        left.pack(fill="y", side="left")
        left.pack_propagate(False)
        self._build_device_panel(left)

        # 右侧内容区
        content = ttk.Frame(body)
        content.pack(fill="both", expand=True, padx=(6, 0))
        self._build_content(content)

        # 底部状态栏
        status = ttk.Frame(self, style="Panel.TFrame", height=24)
        status.pack(fill="x", side="bottom")
        status.pack_propagate(False)
        tk.Frame(self, bg=LINE, height=1).pack(fill="x", side="bottom")
        self.status_var = tk.StringVar(value="就绪")
        self.bottom_status_label = tk.Label(status, textvariable=self.status_var, bg=PANEL, fg=FG_DIM,
                 font=(FONT, 8), anchor="w")
        self.bottom_status_label.pack(side="left", fill="x", expand=True, padx=10)
        tk.Label(status, text=f"scrcpy 5.0.1  ·  ADB 1.0.41", bg=PANEL, fg=FG_MUTE,
                 font=(FONT, 8), anchor="e").pack(side="right", padx=10)

    def _build_device_panel(self, parent):
        head = ttk.Frame(parent, style="Panel.TFrame")
        head.pack(fill="x", padx=12, pady=(10, 6))
        tk.Label(head, text="设备管理", bg=PANEL, fg=FG, font=(FONT, 11, "bold")).pack(side="left")
        ttk.Button(head, text="↻ 刷新", command=self.refresh_devices, width=6).pack(side="right")

        # 扫描WiFi - 显眼主按钮（仿原软件按钮区）
        scan_btn = ttk.Button(parent, text="⌁  扫描 WiFi", style="Accent.TButton",
                              command=self.open_scan_wifi)
        scan_btn.pack(fill="x", padx=12, pady=(0, 7), ipady=4)

        # 过滤（分段式）
        filt = tk.Frame(parent, bg=PANEL2, padx=3, pady=3)
        filt.pack(fill="x", padx=12, pady=(0, 5))
        self.filter_var = tk.StringVar(value="全部")
        self.filter_btns = {}
        for text in ("全部", "USB", "无线"):
            b = tk.Label(filt, text=text, bg=PANEL2, fg=FG_DIM, font=(FONT, 9),
                         cursor="hand2", padx=6, pady=2)
            b.pack(side="left", fill="x", expand=True)
            b.bind("<Button-1>", lambda e, t=text: self._set_filter(t))
            self.filter_btns[text] = b
        self._paint_filter()

        # 设备列表容器（用独立 Frame 包裹 canvas+scroll，避免 expand 挤掉底部按钮）
        list_area = ttk.Frame(parent, style="Panel.TFrame")
        list_area.pack(fill="both", expand=True, padx=12, pady=2)
        canvas = tk.Canvas(list_area, bg=PANEL, highlightthickness=0)
        scroll = ttk.Scrollbar(list_area, orient="vertical", command=canvas.yview)
        self.dev_frame = ttk.Frame(canvas, style="Panel.TFrame")
        self.dev_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.dev_frame, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(fill="both", expand=True, side="left")
        scroll.pack(fill="y", side="right")

        # 底部：设备计数 + 停止投屏
        bot = ttk.Frame(parent, style="Panel.TFrame")
        bot.pack(fill="x", padx=12, pady=7)
        self.dev_count_var = tk.StringVar(value="设备 0")
        tk.Label(bot, textvariable=self.dev_count_var, bg=PANEL, fg=FG_DIM,
                 font=(FONT, 9)).pack(side="left")
        ttk.Button(bot, text="停止投屏", command=self.stop_mirror, width=8).pack(side="right")

    def _set_filter(self, text):
        self.filter_var.set(text)
        self._paint_filter()
        self._render_devices()

    def _paint_filter(self):
        cur = self.filter_var.get() if hasattr(self, "filter_var") else "全部"
        for text, b in getattr(self, "filter_btns", {}).items():
            on = text == cur
            b.configure(bg=ACCENT_SOFT if on else PANEL2,
                        fg=ACCENT if on else FG_DIM)

    def _build_content(self, parent):
        nb = ttk.Notebook(parent)
        nb.pack(fill="both", expand=True, pady=(6, 0))
        self.nb = nb

        self.page_mirror = ttk.Frame(nb)
        self.page_quick = ttk.Frame(nb)
        self.page_adb = ttk.Frame(nb)
        self.page_apps = ttk.Frame(nb)
        self.page_settings = ttk.Frame(nb)
        nb.add(self.page_mirror, text="  投屏控制  ")
        nb.add(self.page_quick, text="  快捷操作  ")
        nb.add(self.page_apps, text="  应用管理  ")
        nb.add(self.page_adb, text="  ADB 命令  ")
        nb.add(self.page_settings, text="  设置  ")

        self._build_mirror_page(self.page_mirror)
        self._build_quick_page(self.page_quick)
        self._build_apps_page(self.page_apps)
        self._build_adb_page(self.page_adb)
        self._build_settings_page(self.page_settings)

    # ------------------------------------------------------------ 投屏页
    def _build_mirror_page(self, p):
        tk.Label(p, text="投屏控制", bg=BG, fg=FG, font=(FONT, 14, "bold")).pack(anchor="w", padx=14, pady=(10, 2))
        tk.Label(p, text="双击左侧设备列表中的设备，即可开始投屏", bg=BG, fg=FG_DIM,
                 font=(FONT, 9)).pack(anchor="w", padx=14)

        # 单栏：参数卡片铺满
        split = ttk.Frame(p)
        split.pack(fill="both", expand=True, padx=14, pady=8)

        card = ttk.Frame(split, style="Card.TFrame")
        card.pack(fill="both", expand=True)

        # 当前设备
        tk.Label(card, text="当前设备", bg=CARD, fg=FG_DIM, font=(FONT, 9)).pack(anchor="w", padx=14, pady=(10, 1))
        self.mirror_dev_var = tk.StringVar(value="未选择设备")
        self.mirror_device_label = tk.Label(card, textvariable=self.mirror_dev_var, bg=CARD, fg=ACCENT,
                 font=(FONT, 12, "bold"), anchor="w")
        self.mirror_device_label.pack(fill="x", padx=14, pady=(0, 7))
        tk.Frame(card, bg=LINE, height=1).pack(fill="x", padx=14, pady=(0, 7))

        # 参数区：三列对齐
        cols = ttk.Frame(card, style="Card.TFrame")
        cols.pack(fill="x", padx=14)
        for i in range(3):
            cols.grid_columnconfigure(i, weight=1)
        self._combo_row(cols, 0, "分辨率", "max_size", ["原始", "1080", "720", "480"], 0)
        self._combo_row(cols, 0, "码率", "bitrate", ["2M", "4M", "8M", "16M"], 1)
        self._combo_row(cols, 0, "帧率", "fps", ["30", "60", "90", "120"], 2)

        tk.Label(card, text="高级选项", bg=CARD, fg=FG, font=(FONT, 10, "bold")).pack(anchor="w", padx=14, pady=(10, 4))
        opts = ttk.Frame(card, style="Card.TFrame")
        opts.pack(fill="x", padx=14)
        for i in range(3):
            opts.grid_columnconfigure(i, weight=1)
        self._check(opts, 0, "音频转发", "audio")
        self._check(opts, 1, "窗口置顶", "always_on_top")
        self._check(opts, 2, "投屏后息屏", "turn_screen_off")
        self._check(opts, 3, "显示触摸", "show_touches")
        self._check(opts, 4, "全屏启动", "fullscreen")
        self._check(opts, 5, "", "_dummy_none", visible=False)

        # 操作按钮：停止 + 截图（开始投屏改为双击设备）
        btns = ttk.Frame(card, style="Card.TFrame")
        btns.pack(fill="x", padx=14, pady=(12, 10))
        ttk.Button(btns, text="■  停止投屏", style="Danger.TButton",
                   command=self.stop_mirror).pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 5))
        ttk.Button(btns, text="◉  截图", command=self.screenshot).pack(side="right", fill="x", expand=True, ipady=4, padx=(5, 0))

        # 底部可折叠操作提示
        tip = ttk.Frame(p, style="Card.TFrame")
        tip.pack(fill="x", padx=14, pady=(0, 8))
        self.tip_expanded = tk.BooleanVar(value=False)
        def toggle_tip():
            self.tip_expanded.set(not self.tip_expanded.get())
            if self.tip_expanded.get():
                for line in self._tip_lines:
                    tk.Label(tip_body, text=line, bg=CARD, fg=FG_DIM, font=(FONT, 9),
                             anchor="w", justify="left").pack(fill="x", padx=18, pady=1)
                self.tip_arrow.set("▾")
            else:
                for w in tip_body.winfo_children():
                    w.destroy()
                self.tip_arrow.set("▸")
        head = ttk.Frame(tip, style="Card.TFrame")
        head.pack(fill="x")
        self.tip_arrow = tk.StringVar(value="▸")
        tk.Button(head, textvariable=self.tip_arrow, command=toggle_tip,
                  bg=CARD, fg=FG_DIM, bd=0, font=(FONT, 12), cursor="hand2").pack(side="left", padx=(12, 4))
        tk.Button(head, text="操作提示", command=toggle_tip,
                  bg=CARD, fg=FG, bd=0, font=(FONT, 10, "bold"), cursor="hand2").pack(side="left")
        tip_body = ttk.Frame(tip, style="Card.TFrame")
        tip_body.pack(fill="x", pady=(4, 10))
        self._tip_lines = [
            "• 投屏窗口内：左键点击/拖动 = 触摸，右键 = 返回，中键 = 主页",
            "• 键盘直接输入文字；Alt+f 切换全屏；Ctrl+s 截图",
            "• 首次使用请在手机「开发者选项」开启 USB 调试",
            "• 小米等设备需额外开启「USB 调试（安全设置）」才能反向控制",
        ]

    def _combo_row(self, parent, row, label, key, values, col):
        r = ttk.Frame(parent, style="Card.TFrame")
        r.grid(row=row, column=col, sticky="w", pady=5, padx=(0, 24))
        tk.Label(r, text=label, bg=CARD, fg=FG_DIM, font=(FONT, 10), width=7, anchor="w").pack(side="left")
        var = tk.StringVar(value=str(self.cfg.get(key, values[0])))
        combo = ttk.Combobox(r, textvariable=var, values=values, width=12, state="readonly")
        combo.pack(side="left", padx=(4, 0))
        combo.bind("<<ComboboxSelected>>", lambda e: (self.cfg.__setitem__(key, var.get()), save_config(self.cfg)))
        setattr(self, f"var_{key}", var)

    def _check(self, parent, col, label, key, visible=True):
        var = tk.BooleanVar(value=bool(self.cfg.get(key, False)))
        if not visible:
            return
        cb = ttk.Checkbutton(parent, text=label, variable=var,
                             command=lambda: (self.cfg.__setitem__(key, var.get()), save_config(self.cfg)))
        cb.grid(row=col // 3, column=col % 3, sticky="w", padx=(0, 8), pady=4)
        setattr(self, f"var_{key}", var)

    # ------------------------------------------------------------ 快捷操作页
    def _build_quick_page(self, p):
        tk.Label(p, text="快捷操作", bg=BG, fg=FG, font=(FONT, 14, "bold")).pack(anchor="w", padx=24, pady=(20, 3))
        tk.Label(p, text="通过 ADB 向设备发送按键与操作", bg=BG, fg=FG_DIM, font=(FONT, 10)).pack(anchor="w", padx=20)

        card = ttk.Frame(p, style="Card.TFrame")
        card.pack(fill="x", padx=20, pady=16, ipadx=8, ipady=12)
        actions = [
            ("主页", "3"), ("返回", "4"), ("最近任务", "187"), ("电源", "26"),
            ("音量+", "24"), ("音量-", "25"), ("静音", "0"), ("亮度+", "bright+"),
            ("亮度-", "bright-"), ("自动亮度", "auto-bright"),
        ]
        for i, (name, code) in enumerate(actions):
            row, col = divmod(i, 4)
            ttk.Button(card, text=name, width=11,
                       command=lambda c=code, n=name: self.send_key(c, n)).grid(
                           row=row, column=col, padx=5, pady=5, ipady=3)

        card2 = ttk.Frame(p, style="Card.TFrame")
        card2.pack(fill="x", padx=20, pady=(0, 16), ipadx=8, ipady=12)
        tk.Label(card2, text="文件发送", bg=CARD, fg=FG, font=(FONT, 11, "bold")).pack(anchor="w", padx=16, pady=(10, 6))
        row = ttk.Frame(card2, style="Card.TFrame")
        row.pack(fill="x", padx=16, pady=6)
        self.file_var = tk.StringVar()
        self.file_entry = ttk.Entry(row, textvariable=self.file_var)
        self.file_entry.pack(side="left", fill="x", expand=True, ipady=4)
        ttk.Button(row, text="选择文件", command=self.choose_file, width=9).pack(side="left", padx=(6, 4))
        ttk.Button(row, text="选择文件夹", command=self.choose_folder, width=9).pack(side="left", padx=4)
        ttk.Button(row, text="发送", style="Accent.TButton",
                   command=self.send_file, width=7).pack(side="left", padx=(4, 0))
        row2 = ttk.Frame(card2, style="Card.TFrame")
        row2.pack(fill="x", padx=16, pady=(0, 8))
        tk.Label(row2, text="接收目录:", bg=CARD, fg=FG_DIM, font=(FONT, 10)).pack(side="left")
        self.recv_dir_var = tk.StringVar(value=self.cfg.get("recv_dir", "/sdcard/Download"))
        ttk.Entry(row2, textvariable=self.recv_dir_var, width=30).pack(side="left", padx=6)

        progress_row = ttk.Frame(card2, style="Card.TFrame")
        progress_row.pack(fill="x", padx=16, pady=(0, 8))
        self.transfer_status_var = tk.StringVar(value="传输就绪")
        self.transfer_progress_var = tk.IntVar(value=0)
        tk.Label(progress_row, textvariable=self.transfer_status_var, bg=CARD,
                 fg=FG_DIM, font=(FONT, 9), anchor="w").pack(side="left", fill="x", expand=True)
        ttk.Progressbar(progress_row, mode="determinate", length=140, maximum=100,
                        variable=self.transfer_progress_var).pack(side="left", padx=6)
        self.transfer_cancel_btn = ttk.Button(progress_row, text="取消",
                                              command=self.cancel_transfer,
                                              state="disabled", width=6)
        self.transfer_cancel_btn.pack(side="left")

        card3 = ttk.Frame(p, style="Card.TFrame")
        card3.pack(fill="x", padx=20, pady=(0, 16), ipadx=8, ipady=12)
        tk.Label(card3, text="屏幕操作", bg=CARD, fg=FG, font=(FONT, 11, "bold")).pack(anchor="w", padx=16, pady=(10, 6))
        row2 = ttk.Frame(card3, style="Card.TFrame")
        row2.pack(fill="x", padx=16, pady=6)
        for name, cmd in [("点亮屏幕", "224"), ("关闭屏幕", "223"), ("截图", "screenshot")]:
            ttk.Button(row2, text=name, width=12,
                       command=lambda c=cmd, n=name: self.send_key(c, n)).pack(side="left", padx=6, ipady=4)

    # ------------------------------------------------------------ 应用管理页
    def _build_apps_page(self, p):
        tk.Label(p, text="应用管理", bg=BG, fg=FG, font=(FONT, 14, "bold")).pack(anchor="w", padx=24, pady=(20, 3))
        tk.Label(p, text="安装 APK、管理设备应用", bg=BG, fg=FG_DIM, font=(FONT, 10)).pack(anchor="w", padx=20)

        card = ttk.Frame(p, style="Card.TFrame")
        card.pack(fill="x", padx=20, pady=16, ipadx=8, ipady=12)
        tk.Label(card, text="安装应用", bg=CARD, fg=FG, font=(FONT, 11, "bold")).pack(anchor="w", padx=16, pady=(10, 6))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", padx=16, pady=6)
        self.apk_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.apk_var).pack(side="left", fill="x", expand=True, ipady=3)
        ttk.Button(row, text="选择文件", command=self.pick_apk).pack(side="left", padx=6)
        ttk.Button(row, text="安装", style="Accent.TButton", command=self.install_apk).pack(side="left", padx=6)

        card2 = ttk.Frame(p, style="Card.TFrame")
        card2.pack(fill="x", padx=20, pady=(0, 16), ipadx=8, ipady=12)
        tk.Label(card2, text="应用列表（第三方应用）", bg=CARD, fg=FG, font=(FONT, 11, "bold")).pack(anchor="w", padx=16, pady=(10, 6))
        row2 = ttk.Frame(card2, style="Card.TFrame")
        row2.pack(fill="x", padx=16, pady=(0, 6))
        ttk.Button(row2, text="刷新列表", command=self.list_packages).pack(side="left", ipady=3)
        ttk.Button(row2, text="卸载选中", command=self.uninstall_package).pack(side="left", padx=6, ipady=3)
        self.pkg_list = tk.Listbox(card2, bg=PANEL2, fg=FG, selectbackground=ACCENT,
                                   font=(MONO, 9), height=7, highlightthickness=0, borderwidth=0)
        self.pkg_list.pack(fill="both", expand=True, padx=16, pady=6)

    # ------------------------------------------------------------ ADB 页
    def _build_adb_page(self, p):
        tk.Label(p, text="ADB 命令", bg=BG, fg=FG, font=(FONT, 14, "bold")).pack(anchor="w", padx=24, pady=(20, 3))
        tk.Label(p, text="直接向设备发送 ADB Shell 命令", bg=BG, fg=FG_DIM, font=(FONT, 10)).pack(anchor="w", padx=20)

        card = ttk.Frame(p, style="Card.TFrame")
        card.pack(fill="x", padx=20, pady=16, ipadx=8, ipady=12)
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", padx=16, pady=8)
        self.cmd_var = tk.StringVar(value="getprop ro.product.model")
        ttk.Entry(row, textvariable=self.cmd_var, font=(MONO, 11)).pack(side="left", fill="x", expand=True, ipady=4)
        ttk.Button(row, text="执行", style="Accent.TButton", command=self.run_adb_cmd).pack(side="left", padx=6)
        quick = ttk.Frame(card, style="Card.TFrame")
        quick.pack(fill="x", padx=16, pady=(0, 6))
        for name, cmd in [("设备信息", "getprop"), ("电池", "dumpsys battery"),
                          ("分辨率", "wm size"), ("内存", "cat /proc/meminfo | head -5")]:
            ttk.Button(quick, text=name, command=lambda c=cmd: (self.cmd_var.set(c), self.run_adb_cmd())).pack(side="left", padx=(0, 6))

        out = ttk.Frame(p, style="Card.TFrame")
        out.pack(fill="both", expand=True, padx=20, pady=(0, 20))
        self.adb_output = scrolledtext.ScrolledText(out, bg="#1b1c1e", fg="#c9d1d9",
                                                    font=(MONO, 10), insertbackground=FG,
                                                    highlightthickness=0, borderwidth=0)
        self.adb_output.pack(fill="both", expand=True, padx=10, pady=10)

    # ------------------------------------------------------------ 设置页
    def _build_settings_page(self, p):
        tk.Label(p, text="设置", bg=BG, fg=FG, font=(FONT, 14, "bold")).pack(anchor="w", padx=24, pady=(20, 3))

        card = ttk.Frame(p, style="Card.TFrame")
        card.pack(fill="x", padx=20, pady=16, ipadx=8, ipady=12)
        tk.Label(card, text="无线连接端口", bg=CARD, fg=FG, font=(FONT, 11, "bold")).pack(anchor="w", padx=16, pady=(10, 6))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", padx=16, pady=6)
        tk.Label(row, text="端口:", bg=CARD, fg=FG_DIM, font=(FONT, 10)).pack(side="left")
        self.wport_var = tk.StringVar(value=str(self.cfg.get("wireless_port", "5555")))
        ttk.Entry(row, textvariable=self.wport_var, width=10).pack(side="left", padx=6)
        tk.Label(row, text="扫描网段:", bg=CARD, fg=FG_DIM, font=(FONT, 10)).pack(side="left", padx=(16, 0))
        self.subnet_var = tk.StringVar(value=str(self.cfg.get("subnet", "")))
        ttk.Entry(row, textvariable=self.subnet_var, width=14).pack(side="left", padx=6)
        tk.Label(row, text="(留空自动检测，如 192.168.1)", bg=CARD, fg=FG_DIM, font=(FONT, 8)).pack(side="left")

        card2 = ttk.Frame(p, style="Card.TFrame")
        card2.pack(fill="x", padx=20, pady=(0, 16), ipadx=8, ipady=12)
        tk.Label(card2, text="运行时信息", bg=CARD, fg=FG, font=(FONT, 11, "bold")).pack(anchor="w", padx=16, pady=(10, 6))
        info = [
            f"运行模式: {'单文件 exe' if is_frozen() else '源码'}",
            f"scrcpy 引擎: {SCRCPY_EXE.name if SCRCPY_EXE.exists() else '缺失'}",
            f"ADB: {ADB_EXE.name if ADB_EXE.exists() else '缺失'}",
            f"数据目录: {user_dir()}",
            f"截图目录: {SHOTS_DIR}",
        ]
        for line in info:
            tk.Label(card2, text=line, bg=CARD, fg=FG_DIM, font=(MONO, 9),
                     anchor="w", justify="left").pack(fill="x", padx=16, pady=2)
        ttk.Button(card2, text="保存设置", command=self.save_settings).pack(anchor="w", padx=16, pady=12)

    def save_settings(self):
        self.cfg["wireless_port"] = self.wport_var.get().strip() or "5555"
        self.cfg["subnet"] = self.subnet_var.get().strip()
        save_config(self.cfg)
        messagebox.showinfo("设置", "设置已保存", parent=self)

    # ============================================================ 设备逻辑
    def refresh_devices(self):
        if self.refreshing:
            return
        self.refreshing = True
        self.set_status("正在扫描设备...")
        # 超时保护：8 秒后强制解锁，防止异常导致永久锁定
        self.after(8000, lambda: setattr(self, "refreshing", False))
        threading.Thread(target=self._refresh_worker, daemon=True).start()

    def _collect_device_detail(self, d):
        """采集单台设备的电量/Android版本/延迟（后台线程调用）"""
        serial = d["serial"]
        online = d["status"] == "device"
        # 电量
        if online:
            try:
                c, o = adb(["shell", "dumpsys", "battery"], serial=serial, timeout=8)
                m = re.search(r"level:\s*(\d+)", o)
                if m:
                    d["battery"] = m.group(1)
            except Exception:
                pass
            # Android 版本
            try:
                c, o = adb(["shell", "getprop", "ro.build.version.release"], serial=serial, timeout=8)
                v = o.strip().splitlines()
                if v and v[0]:
                    d["android"] = v[0]
            except Exception:
                pass
        # 无线设备延迟（ping IP）
        if d["kind"] == "无线" and ":" in serial:
            ip = serial.split(":")[0]
            try:
                out = subprocess.run(["ping", "-n", "1", "-w", "800", ip],
                                     capture_output=True, text=True, timeout=4,
                                     creationflags=no_window_flags()).stdout
                m = re.search(r"(?:time|时间)[=<]\s*(\d+)\s*ms", out, re.I)
                d["latency"] = m.group(1) if m else None
            except Exception:
                d["latency"] = None
        # 是否 adb 已连接（无线）
        if d["kind"] == "无线":
            d["connected"] = online
        return d

    def _refresh_worker(self):
        try:
            code, out = adb(["devices", "-l"], timeout=15)
        except Exception:
            code, out = -1, ""
        devs = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.lower().startswith("list of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if not parts:
                continue
            serial = parts[0]
            status = parts[1] if len(parts) > 1 else "unknown"
            model = ""
            for part in parts[2:]:
                if part.startswith("model:"):
                    model = part.split(":", 1)[1]
                elif part.startswith("device:"):
                    model = model or part.split(":", 1)[1]
            kind = "无线" if ":" in serial and serial[0].isdigit() else "USB"
            devs.append({"serial": serial, "status": status, "model": model or serial,
                         "kind": kind, "battery": None, "android": None,
                         "latency": None, "connected": False})
        # 并发采集设备详情（每台独立，失败不影响其他）
        if devs:
            with ThreadPoolExecutor(max_workers=max(1, len(devs))) as ex:
                list(ex.map(self._collect_device_detail, devs))
        self.msg_queue.put(("devices", devs))

    def _render_devices(self):
        for w in self.dev_frame.winfo_children():
            w.destroy()
        self.dev_card_map = {}
        f = self.filter_var.get()
        shown = [d for d in self.devices if f == "全部" or d["kind"] == f]
        if not shown:
            empty = tk.Frame(self.dev_frame, bg=PANEL)
            empty.pack(fill="x", pady=30, padx=8)
            # 简易空状态插画：圆角方框 + 手机轮廓
            cv = tk.Canvas(empty, width=56, height=56, bg=PANEL, highlightthickness=0)
            cv.pack()
            cv.create_rectangle(18, 6, 38, 50, outline=FG_MUTE, width=2)
            cv.create_line(24, 10, 32, 10, fill=FG_MUTE, width=2)
            cv.create_oval(25, 43, 31, 49, outline=FG_MUTE, width=1)
            tk.Label(empty, text="暂无设备", bg=PANEL, fg=FG_DIM,
                     font=(FONT, 11, "bold")).pack(pady=(8, 2))
            tk.Label(empty, text="USB 连接请开启调试并授权\n无线连接请先点「扫描 WiFi」",
                     bg=PANEL, fg=FG_MUTE, font=(FONT, 9), justify="center").pack()
            return
        for d in shown:
            sel = self.selected and d["serial"] == self.selected["serial"]
            online = d["status"] == "device"
            base_bg = SEL if sel else CARD
            card = tk.Frame(self.dev_frame, bg=base_bg, cursor="hand2",
                            highlightthickness=2 if sel else 1,
                            highlightbackground=ACCENT if sel else LINE)
            card.pack(fill="x", padx=1, pady=4, ipadx=7, ipady=6)
            bg_widgets = [card]  # 跟随选中/hover 改色的控件

            # 首行：状态灯 + 型号 + 连接类型标签（USB/WiFi）
            top = tk.Frame(card, bg=base_bg)
            top.pack(fill="x")
            bg_widgets.append(top)
            top.grid_columnconfigure(1, weight=1)
            dot = tk.Canvas(top, width=10, height=10, bg=base_bg, highlightthickness=0)
            dot.grid(row=0, column=0, sticky="w")
            dot.create_oval(1, 1, 9, 9, fill=SUCCESS if online else WARN, outline="")
            bg_widgets.append(dot)
            model_text = d["model"] if len(d["model"]) <= 18 else d["model"][:17] + "…"
            m_lbl = tk.Label(top, text=model_text, bg=base_bg, fg=FG,
                             font=(FONT, 10, "bold"), anchor="w")
            m_lbl.grid(row=0, column=1, sticky="w", padx=5)
            bg_widgets.append(m_lbl)
            kind_label = "WiFi" if d["kind"] == "无线" else "USB"
            tag_bg = ACCENT_SOFT if d["kind"] == "无线" else PANEL2
            tag_fg = ACCENT if d["kind"] == "无线" else FG_DIM
            tk.Label(top, text=kind_label, bg=tag_bg, fg=tag_fg,
                     font=(FONT, 8, "bold"), padx=5, pady=1).grid(row=0, column=2, sticky="e")

            # 第二行：序列号 / IP + 在线状态
            serial_line = f"{d['serial']} · {'在线' if online else '离线'}"
            serial_text = serial_line if len(serial_line) <= 28 else serial_line[:27] + "…"
            s_lbl = tk.Label(card, text=serial_text, bg=base_bg, fg=FG_DIM,
                             font=(FONT, 8), anchor="w")
            s_lbl.pack(fill="x", padx=(17, 0), pady=(3, 0))
            bg_widgets.append(s_lbl)

            # 第三行：详情（USB=电量/Android，无线=延迟/已连接）
            if d["kind"] == "无线":
                lat = d.get("latency")
                if lat:
                    detail = f"延迟 {lat}ms · {'已连接' if d.get('connected') else '未连接'}"
                else:
                    detail = "已连接" if d.get("connected") else "点击连接"
            else:
                parts = []
                if online and d.get("battery"):
                    parts.append(f"电量 {d['battery']}%")
                if online and d.get("android"):
                    parts.append(f"Android {d['android']}")
                detail = " · ".join(parts) if parts else ("在线 · 可投屏" if online else "未授权 / 离线")
            d_lbl = tk.Label(card, text=detail, bg=base_bg, fg=FG_MUTE,
                             font=(FONT, 8), anchor="w")
            d_lbl.pack(fill="x", padx=(17, 0), pady=(2, 0))
            bg_widgets.append(d_lbl)

            self.dev_card_map[d["serial"]] = {"card": card, "widgets": bg_widgets}

            # 事件绑定：单击选中（轻量，不重建列表）、双击投屏
            # 关键：递归绑定到所有子控件，否则点在文字上不会触发父控件的双击
            def bind_events(w):
                w.bind("<Button-1>", lambda e, dd=d: self.select_device(dd))
                w.bind("<Double-Button-1>", lambda e, dd=d: self._device_double(dd))
                for c in w.winfo_children():
                    bind_events(c)
            bind_events(card)
            card.bind("<Enter>", lambda e, dd=d: self._hover_device(dd, True))
            card.bind("<Leave>", lambda e, dd=d: self._hover_device(dd, False))

    def _set_card_bg(self, d, bg):
        """只改卡片颜色，不重建控件（保证双击的两次点击落在同一控件上）"""
        item = getattr(self, "dev_card_map", {}).get(d["serial"])
        if not item:
            return
        for w in item["widgets"]:
            try:
                w.configure(bg=bg)
            except Exception:
                pass
        try:
            sel = self.selected and self.selected["serial"] == d["serial"]
            item["card"].configure(highlightbackground=ACCENT if sel else LINE,
                                   highlightthickness=2 if sel else 1)
        except Exception:
            pass

    def _hover_device(self, d, entering):
        sel = self.selected and self.selected["serial"] == d["serial"]
        if entering:
            self._set_card_bg(d, ACCENT_SOFT if sel else CARD_HI)
        else:
            self._set_card_bg(d, SEL if sel else CARD)

    def _device_double(self, d):
        """双击设备：选中并直接开始投屏"""
        self.select_device(d)
        self.start_mirror()

    def select_device(self, d):
        self.selected = d
        self.mirror_dev_var.set(f"{d['model']}  ({d['serial']})")
        self.set_status(f"已选择设备: {d['model']}")
        # 只更新所有卡片的选中配色，不重建列表
        if not hasattr(self, "dev_card_map"):
            return
        for dd in self.devices:
            sel = dd["serial"] == d["serial"]
            self._set_card_bg(dd, SEL if sel else CARD)

    def require_device(self):
        if not self.selected:
            messagebox.showwarning("提示", "请先在左侧选择一台设备", parent=self)
            return False
        return True

    # ============================================================ 投屏逻辑
    def build_scrcpy_args(self, serial):
        args = [str(SCRCPY_EXE), "-s", serial]
        size = self.cfg.get("max_size", "1080")
        if size and size != "原始":
            args.append(f"--max-size={size}")
        if self.cfg.get("bitrate"):
            args.append(f"--video-bit-rate={self.cfg['bitrate']}")
        if self.cfg.get("fps"):
            args.append(f"--max-fps={self.cfg['fps']}")
        if not self.cfg.get("audio", False):
            args.append("--no-audio")
        if self.cfg.get("always_on_top"):
            args.append("--always-on-top")
        if self.cfg.get("turn_screen_off"):
            args.append("--turn-screen-off")
        if self.cfg.get("show_touches"):
            args.append("--show-touches")
        # 固定投屏窗口为设备比例，并在屏幕内居中，避免窗口超出屏幕后
        # 底部 scrcpy/ADB 状态文字被屏幕边缘裁掉。
        if not self.cfg.get("fullscreen"):
            device_w, device_h = get_device_resolution(serial)
            try:
                max_size = int(size) if size and size != "原始" else 0
            except (TypeError, ValueError):
                max_size = 0
            scale = min(max_size / device_w, 1.0) if max_size else 1.0
            content_w = max(1, round(device_w * scale))
            content_h = max(1, round(device_h * scale))
            sw = self.winfo_screenwidth()
            sh = self.winfo_screenheight()
            fit = min(max(480, int(sw * 0.86)) / content_w,
                      max(400, int(sh * 0.84)) / content_h)
            win_w = max(480, min(sw, int(content_w * fit)))
            win_h = max(400, min(sh, int(content_h * fit)))
            # SDL 客户端区域之外还有标题栏和窗口边框，预留少量空间。
            win_h = min(sh, win_h + 34)
            win_x = max(0, (sw - win_w) // 2)
            win_y = max(0, (sh - win_h) // 2)
            args += [f"--window-width={win_w}", f"--window-height={win_h}",
                     f"--window-x={win_x}", f"--window-y={win_y}"]
        if self.cfg.get("fullscreen"):
            args.append("--fullscreen")
        model = self.selected.get("model", "device") if self.selected else "device"
        safe = "".join(c for c in model if c.isalnum() or c in "-_ ") or "device"
        args.append(f"--window-title={APP_NAME} - {safe}")
        return args

    def start_mirror(self):
        if not self.require_device():
            return
        if self.mirror_proc and self.mirror_proc.poll() is None:
            messagebox.showinfo("提示", "投屏已在运行中", parent=self)
            return
        if not SCRCPY_EXE.exists():
            messagebox.showerror("错误", "投屏引擎缺失，请检查安装完整性", parent=self)
            return
        args = self.build_scrcpy_args(self.selected["serial"])
        try:
            env = os.environ.copy()
            env["ADB"] = str(ADB_EXE)
            self.mirror_proc = subprocess.Popen(
                args, cwd=str(SCRCPY_EXE.parent), env=env,
                creationflags=no_window_flags(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.set_status(f"投屏已启动: {self.selected['model']}")
            self.msg_queue.put(("mirror_started", None))
        except Exception as e:
            messagebox.showerror("错误", f"启动投屏失败: {e}", parent=self)

    def stop_mirror(self):
        if self.mirror_proc and self.mirror_proc.poll() is None:
            try:
                self.mirror_proc.terminate()
                self.mirror_proc.wait(timeout=5)
            except Exception:
                try:
                    self.mirror_proc.kill()
                except Exception:
                    pass
            self.set_status("投屏已停止")
            self.msg_queue.put(("mirror_stopped", None))
        else:
            self.set_status("当前没有运行中的投屏")

    # ============================================================ 功能
    def send_key(self, code, name):
        if not self.require_device():
            return
        if code == "screenshot":
            self.screenshot()
            return
        if code in ("bright+", "bright-", "auto-bright"):
            self.adjust_brightness(code)
            return
        self._adb_async(["shell", "input", "keyevent", code], f"已发送: {name}")

    def adjust_brightness(self, action):
        """调节屏幕亮度：先关自动亮度，再读写 screen_brightness(1-255)"""
        serial = self.selected["serial"]
        self.set_status("正在调节亮度...")
        def worker():
            if action == "auto-bright":
                # 切换自动亮度：当前为 0 则开启，否则关闭
                c, out = adb(["shell", "settings", "get", "system",
                              "screen_brightness_mode"], serial=serial, timeout=20)
                cur_mode = out.strip() or "0"
                new_mode = "1" if cur_mode == "0" else "0"
                adb(["shell", "settings", "put", "system",
                     "screen_brightness_mode", new_mode], serial=serial, timeout=20)
                msg = "已开启自动亮度" if new_mode == "1" else "已关闭自动亮度"
            else:
                # 自动亮度开启时手动调节无效，先关闭
                adb(["shell", "settings", "put", "system",
                     "screen_brightness_mode", "0"], serial=serial, timeout=20)
                # 读取当前亮度并 ±20 步进
                c, out = adb(["shell", "settings", "get", "system",
                              "screen_brightness"], serial=serial, timeout=20)
                try:
                    cur = int(out.strip())
                except Exception:
                    cur = 128
                step = 20 if action == "bright+" else -20
                new = max(1, min(255, cur + step))
                adb(["shell", "settings", "put", "system",
                     "screen_brightness", str(new)], serial=serial, timeout=20)
                msg = f"亮度 {cur} → {new}"
            self.msg_queue.put(("brightness_done", msg))
        threading.Thread(target=worker, daemon=True).start()

    def choose_file(self):
        path = filedialog.askopenfilename(
            title="选择要发送到手机的文件",
            filetypes=[("所有文件", "*.*")], parent=self)
        if path:
            self.file_var.set(path)
            self.set_status(f"已选择文件: {Path(path).name}")

    def choose_folder(self):
        path = filedialog.askdirectory(title="选择要发送到手机的文件夹", parent=self)
        if path:
            self.file_var.set(path)
            self.set_status(f"已选择文件夹: {Path(path).name}")

    def _begin_transfer(self, label):
        self.transfer_cancel.clear()
        self.transfer_proc = None
        self.transfer_progress_var.set(0)
        self.transfer_status_var.set(label)
        self.transfer_cancel_btn.configure(state="normal")

    def _remote_exists(self, serial, path):
        code, _ = adb(["shell", "test", "-e", shell_quote(path)],
                      serial=serial, timeout=15)
        return code == 0

    def _folder_target(self, serial, remote_dir, folder_name):
        target = remote_join(remote_dir, folder_name)
        if not self._remote_exists(serial, target):
            return target
        answer = messagebox.askyesnocancel(
            "目标已存在",
            "手机上已存在同名文件夹：\n\n"
            f"{target}\n\n"
            "是：合并到现有文件夹并覆盖同名文件\n"
            "否：使用带时间戳的新文件夹\n"
            "取消：不发送",
            parent=self)
        if answer is None:
            return None
        if answer:
            return target
        stamp = time.strftime("%Y%m%d_%H%M%S")
        candidate = remote_join(remote_dir, f"{folder_name}_{stamp}")
        index = 1
        while self._remote_exists(serial, candidate) and index < 100:
            candidate = remote_join(remote_dir, f"{folder_name}_{stamp}_{index}")
            index += 1
        return candidate

    def send_file(self):
        if not self.require_device():
            return
        local_value = self.file_var.get().strip().strip('"')
        if not local_value:
            messagebox.showwarning("提示", "请先选择要发送的文件或文件夹", parent=self)
            return
        source = Path(local_value)
        if not source.exists():
            messagebox.showwarning("提示", "所选文件或文件夹不存在", parent=self)
            return
        remote_dir = self.recv_dir_var.get().strip().strip('"') or "/sdcard/Download"
        self.cfg["recv_dir"] = remote_dir
        save_config(self.cfg)
        serial = self.selected["serial"]
        if source.is_dir():
            self._send_folder(source, serial, remote_dir)
        else:
            self._send_single_file(source, serial, remote_dir)

    def _send_single_file(self, source, serial, remote_dir):
        name = source.name
        destination = remote_join(remote_dir, name)
        self._begin_transfer(f"正在发送 {name}")
        self.set_status(f"正在发送 {name} ...")

        def worker():
            code, out = adb(["shell", "mkdir", "-p", shell_quote(remote_dir)],
                            serial=serial, timeout=20)
            if code != 0:
                self.msg_queue.put(("file_sent", (False, name, remote_dir, out)))
                return
            size = source.stat().st_size
            timeout = max(300, min(7200, int(size / 512000) + 120))
            code, out, proc = adb_cancelable(
                ["push", str(source), destination], serial, self.transfer_cancel, timeout)
            self.transfer_proc = proc
            self.msg_queue.put(("file_sent", (code == 0, name, destination, out)))

        threading.Thread(target=worker, daemon=True).start()

    def _send_folder(self, source, serial, remote_dir):
        target = self._folder_target(serial, remote_dir, source.name)
        if not target:
            self.set_status("已取消发送")
            return
        self._begin_transfer("正在统计文件夹内容...")
        self.set_status(f"正在发送文件夹 {source.name} ...")

        def worker():
            try:
                directories = []
                files = []
                for root, dir_names, file_names in os.walk(source, followlinks=False):
                    current = Path(root)
                    visible_dirs = []
                    for d in dir_names:
                        item = current / d
                        if item.is_symlink():
                            continue
                        visible_dirs.append(d)
                        directories.append(item.relative_to(source).as_posix())
                    dir_names[:] = visible_dirs
                    for f in file_names:
                        item = current / f
                        if item.is_file() and not item.is_symlink():
                            files.append(item)
            except Exception as e:
                self.msg_queue.put(("file_sent", (False, source.name, target, str(e))))
                return

            total_size = 0
            for item in files:
                try:
                    total_size += item.stat().st_size
                except OSError:
                    pass
            timeout = max(300, min(7200, int(total_size / 512000) + 120 * len(files)))
            self.msg_queue.put(("transfer_progress",
                                (0, total_size, 0, len(files), "正在创建目录...")))

            mkdir_args = ["shell", "mkdir", "-p", shell_quote(target)]
            for rel in directories:
                mkdir_args.append(shell_quote(remote_join(target, rel)))
            code, out = adb(mkdir_args, serial=serial, timeout=60)
            if code != 0:
                self.msg_queue.put(("file_sent", (False, source.name, target, out)))
                return

            done_size = 0
            done_count = 0
            for item in files:
                if self.transfer_cancel.is_set():
                    self.msg_queue.put(("file_sent", (False, source.name, target, "传输已取消")))
                    return
                rel = item.relative_to(source).as_posix()
                destination = remote_join(target, rel)
                code, out, proc = adb_cancelable(
                    ["push", str(item), destination], serial, self.transfer_cancel, timeout)
                self.transfer_proc = proc
                if code == -2:
                    self.msg_queue.put(("file_sent", (False, source.name, target, "传输已取消")))
                    return
                if code != 0:
                    detail = f"{rel}:\n{out}"
                    self.msg_queue.put(("file_sent", (False, source.name, target, detail)))
                    return
                done_count += 1
                try:
                    done_size += item.stat().st_size
                except OSError:
                    pass
                self.msg_queue.put(("transfer_progress",
                                    (done_size, total_size, done_count, len(files),
                                     f"正在发送 {rel}")))
            self.msg_queue.put(("transfer_progress",
                                (total_size, total_size, len(files), len(files), "传输完成")))
            self.msg_queue.put(("file_sent", (True, source.name, target, "")))

        threading.Thread(target=worker, daemon=True).start()

    def cancel_transfer(self):
        self.transfer_cancel.set()
        self.transfer_status_var.set("正在取消传输...")
        self.set_status("正在取消传输...")

    def screenshot(self):
        if not self.require_device():
            return
        name = time.strftime("%Y%m%d_%H%M%S") + ".png"
        out = SHOTS_DIR / name
        try:
            p = subprocess.run([str(ADB_EXE), "-s", self.selected["serial"], "exec-out", "screencap", "-p"],
                               capture_output=True, timeout=20, creationflags=no_window_flags())
            if p.returncode == 0 and p.stdout[:4] == b"\x89PNG":
                out.write_bytes(p.stdout)
                self.set_status(f"截图已保存: {out}")
                messagebox.showinfo("截图", f"已保存:\n{out}", parent=self)
            else:
                messagebox.showerror("错误", "截图失败，请确认设备已连接且未息屏", parent=self)
        except Exception as e:
            messagebox.showerror("错误", f"截图失败: {e}", parent=self)

    def pick_apk(self):
        path = filedialog.askopenfilename(title="选择 APK 文件", filetypes=[("APK 文件", "*.apk"), ("所有文件", "*.*")])
        if path:
            self.apk_var.set(path)

    def install_apk(self):
        if not self.require_device():
            return
        apk = self.apk_var.get().strip()
        if not apk or not Path(apk).exists():
            messagebox.showwarning("提示", "请先选择有效的 APK 文件", parent=self)
            return
        self.set_status("正在安装 APK...")
        threading.Thread(target=self._install_worker, args=(apk,), daemon=True).start()

    def _install_worker(self, apk):
        serial = self.selected["serial"]
        code, out = adb(["install", "-r", apk], serial=serial, timeout=180)
        ok = code == 0 and ("Success" in out or "success" in out.lower())
        if ok:
            self.msg_queue.put(("toast", ("安装完成", out or "无输出")))
            return
        # 签名冲突：设备已装同名应用但签名不同，需卸载旧版再装
        import re
        m = re.search(r"Existing package\s+(\S+?)\s+signatures do not match", out)
        if m or "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in out.upper():
            pkg = m.group(1) if m else ""
            self.msg_queue.put(("install_conflict", (apk, pkg, out)))
        else:
            self.msg_queue.put(("toast", ("安装失败", out or "无输出")))

    def reinstall_worker(self, apk, pkg):
        """签名冲突后：卸载旧版再安装"""
        serial = self.selected["serial"]
        if pkg:
            self.msg_queue.put(("status", f"正在卸载旧版 {pkg} ..."))
            adb(["uninstall", pkg], serial=serial, timeout=60)
        self.msg_queue.put(("status", "正在重新安装..."))
        code, out = adb(["install", "-r", apk], serial=serial, timeout=180)
        ok = code == 0 and ("Success" in out or "success" in out.lower())
        self.msg_queue.put(("toast", ("安装完成" if ok else "安装失败", out or "无输出")))

    def list_packages(self):
        if not self.require_device():
            return
        code, out = adb(["shell", "pm", "list", "packages", "-3"], serial=self.selected["serial"])
        self.pkg_list.delete(0, "end")
        if code == 0:
            for line in out.splitlines():
                if line.strip().startswith("package:"):
                    self.pkg_list.insert("end", line.strip().split(":", 1)[1])
        self.set_status(f"已加载 {self.pkg_list.size()} 个应用")

    def uninstall_package(self):
        if not self.require_device():
            return
        sel = self.pkg_list.curselection()
        if not sel:
            messagebox.showwarning("提示", "请先选择一个应用", parent=self)
            return
        pkg = self.pkg_list.get(sel[0])
        if not messagebox.askyesno("确认", f"确定要卸载 {pkg} 吗？", parent=self):
            return
        code, out = adb(["uninstall", pkg], serial=self.selected["serial"], timeout=60)
        self.msg_queue.put(("toast", ("卸载完成" if code == 0 else "卸载失败", out)))
        self.list_packages()

    def run_adb_cmd(self):
        if not self.require_device():
            return
        cmd = self.cmd_var.get().strip()
        if not cmd:
            return
        self.set_status("正在执行命令...")
        threading.Thread(target=self._adb_cmd_worker, args=(cmd,), daemon=True).start()

    def _adb_cmd_worker(self, cmd):
        code, out = adb(["shell"] + cmd.split(), serial=self.selected["serial"], timeout=60)
        self.msg_queue.put(("adb_output", (cmd, out, code)))

    # ------------------------------------------------------------ 扫码/扫描WiFi
    def open_scan_wifi(self):
        """打开扫描 WiFi 对话框，发现并连接局域网内的 Android 设备"""
        dlg = tk.Toplevel(self)
        dlg.title("扫描 WiFi 设备")
        dlg.geometry("480x470")
        dlg.configure(bg=BG)
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()

        tk.Label(dlg, text="扫描 WiFi 设备", bg=BG, fg=FG,
                 font=(FONT, 15, "bold")).pack(anchor="w", padx=20, pady=(16, 4))
        tk.Label(dlg, text="扫描同一局域网内已开启「无线调试 / TCP/IP 调试」的手机",
                 bg=BG, fg=FG_DIM, font=(FONT, 10)).pack(anchor="w", padx=20)

        # 网段与端口
        cfg_row = ttk.Frame(dlg, style="Card.TFrame")
        cfg_row.pack(fill="x", padx=20, pady=14, ipadx=6, ipady=8)
        tk.Label(cfg_row, text="网段前缀:", bg=CARD, fg=FG, font=(FONT, 10)).pack(side="left", padx=(10, 4))
        auto_prefix = ".".join(get_local_ip().split(".")[:3])
        subnet_var = tk.StringVar(value=self.cfg.get("subnet", "") or auto_prefix)
        ttk.Entry(cfg_row, textvariable=subnet_var, width=14).pack(side="left", padx=4)
        tk.Label(cfg_row, text="端口:", bg=CARD, fg=FG, font=(FONT, 10)).pack(side="left", padx=(10, 4))
        port_var = tk.StringVar(value=self.cfg.get("wireless_port", "5555"))
        ttk.Entry(cfg_row, textvariable=port_var, width=8).pack(side="left", padx=4)

        # 进度
        prog_var = tk.StringVar(value=f"本机 IP: {get_local_ip()}   |   准备扫描")
        tk.Label(dlg, textvariable=prog_var, bg=BG, fg=FG_DIM,
                 font=(FONT, 9)).pack(anchor="w", padx=20, pady=(0, 6))
        pb = ttk.Progressbar(dlg, mode="determinate", maximum=254)
        pb.pack(fill="x", padx=20)

        # 结果列表
        tk.Label(dlg, text="发现的设备（点击连接）", bg=BG, fg=FG,
                 font=(FONT, 10, "bold")).pack(anchor="w", padx=20, pady=(14, 4))
        lst_frame = ttk.Frame(dlg, style="Card.TFrame")
        lst_frame.pack(fill="both", expand=True, padx=20)
        lst = tk.Listbox(lst_frame, bg=PANEL2, fg=FG, selectbackground=ACCENT,
                         font=(MONO, 11), highlightthickness=0, borderwidth=0)
        lst.pack(fill="both", expand=True, padx=8, pady=8)

        def connect_ip(ip):
            ip = (ip or "").strip()
            if not ip:
                return
            if ":" not in ip:
                ip = f"{ip}:{port_var.get().strip() or '5555'}"
            prog_var.set(f"正在连接 {ip} ...")
            self.set_status(f"正在连接 {ip} ...")
            self.update_idletasks()

            def worker():
                code, out = adb(["connect", ip], timeout=25)
                low = out.lower()
                # adb 成功返回 "connected to ..."；失败返回 "cannot connect" / "unable to connect"
                ok = ("connected to" in low) and ("cannot connect" not in low) and ("unable to connect" not in low)
                self.msg_queue.put(("connect_result", (ok, ip, out, dlg, prog_var)))

            threading.Thread(target=worker, daemon=True).start()

        def on_select(event):
            sel = lst.curselection()
            if sel:
                connect_ip(lst.get(sel[0]))

        lst.bind("<Double-Button-1>", on_select)

        # 手动连接
        manual_row = ttk.Frame(dlg, style="Card.TFrame")
        manual_row.pack(fill="x", padx=20, pady=10, ipadx=6, ipady=8)
        tk.Label(manual_row, text="手动连接:", bg=CARD, fg=FG, font=(FONT, 10)).pack(side="left", padx=(10, 4))
        manual_var = tk.StringVar()
        ttk.Entry(manual_row, textvariable=manual_var, width=22).pack(side="left", padx=4)
        ttk.Button(manual_row, text="连接", command=lambda: connect_ip(manual_var.get().strip()) if manual_var.get().strip() else None).pack(side="left", padx=4)

        # 按钮区
        btn_row = ttk.Frame(dlg)
        btn_row.pack(fill="x", padx=20, pady=(4, 16))

        def do_scan():
            lst.delete(0, "end")
            pb["value"] = 0
            btn_scan.configure(state="disabled")
            prog_var.set("正在扫描局域网，请稍候...")
            self.update_idletasks()

            prefix = subnet_var.get().strip() or auto_prefix
            if not prefix.endswith("."):
                pass

            def worker():
                def on_progress(done, total):
                    self.msg_queue.put(("scan_progress", (done, total, dlg, pb, prog_var)))

                hosts = scan_wifi_devices(port=int(port_var.get().strip() or 5555),
                                          subnet_prefix=prefix, progress_cb=on_progress)
                # 合并当前已连接的无线设备（其端口被 adb 独占，扫描无法发现）
                for d in list(self.devices):
                    if d.get("kind") == "无线" and ":" in d["serial"]:
                        ip = d["serial"].split(":")[0]
                        if ip not in hosts:
                            hosts.insert(0, ip)
                self.msg_queue.put(("scan_result", (hosts, dlg, lst, btn_scan, prog_var)))

            threading.Thread(target=worker, daemon=True).start()

        btn_scan = ttk.Button(btn_row, text="开始扫描", style="Accent.TButton", command=do_scan)
        btn_scan.pack(side="left", ipadx=12)
        ttk.Button(btn_row, text="关闭", command=dlg.destroy).pack(side="left", padx=8)

        # 提示
        hint = ("提示：手机需先开启开发者选项中的「无线调试」，或在电脑上用 USB 连接一次后\n"
                "       执行 adb tcpip 5555，之后即可通过 WiFi 连接。")
        tk.Label(dlg, text=hint, bg=BG, fg=FG_DIM, font=(FONT, 9),
                 justify="left").pack(anchor="w", padx=20, pady=(0, 10))

        do_scan()

    def wifi_connect(self):
        if not self.require_device():
            return
        port = self.wport_var.get().strip() or "5555"
        code, out = adb(["tcpip", port], serial=self.selected["serial"], timeout=30)
        if code != 0:
            messagebox.showerror("错误", f"开启无线调试失败:\n{out}", parent=self)
            return
        ip_code, ip_out = adb(["shell", "ip", "-f", "inet", "addr", "show", "wlan0"], serial=self.selected["serial"])
        ip = ""
        for line in ip_out.splitlines():
            if "inet " in line:
                ip = line.strip().split()[1].split("/")[0]
                break
        if ip:
            self.msg_queue.put(("wifi_prompt", f"{ip}:{port}"))
        else:
            messagebox.showinfo("提示", f"已开启 TCP/IP 模式（端口 {port}）\n\n请在电脑上执行:\nadb connect <手机IP>:{port}", parent=self)

    def _adb_async(self, args, done_msg):
        def worker():
            code, out = adb(args, serial=self.selected["serial"], timeout=30)
            self.msg_queue.put(("adb_done", (done_msg, code, out)))
        threading.Thread(target=worker, daemon=True).start()

    def show_about(self):
        messagebox.showinfo("关于", f"{APP_TITLE} {APP_VERSION}\n\n"
                            "基于官方开源 scrcpy (Apache-2.0) 与 ADB 实现。\n"
                            "支持 Android 投屏、反向控制、截图、应用管理、ADB 命令等功能。\n\n"
                            "仅供学习交流使用。", parent=self)

    def set_status(self, text):
        self.status_var.set(text)
        if hasattr(self, "top_status_var"):
            self.top_status_var.set(text)
            if hasattr(self, "top_dot"):
                color = SUCCESS if ("成功" in text or "已连接" in text or "完成" in text) else \
                        WARN if ("失败" in text or "错误" in text or "未" in text) else ACCENT
                try:
                    self.top_dot.itemconfigure(self.dot_id, fill=color)
                except Exception:
                    pass

    # ------------------------------------------------------------ 消息轮询
    def _poll_queue(self):
        try:
            while True:
                kind, data = self.msg_queue.get_nowait()
                if kind == "auto_scan":
                    # 设备集合变化（USB 插入/拔出、无线连接）时自动刷新列表
                    current = tuple(sorted(d["serial"] for d in self.devices))
                    if data != current:
                        self.refresh_devices()
                elif kind == "devices":
                    self.refreshing = False  # 重置刷新锁，允许后续刷新
                    self.devices = data
                    self.dev_count_var.set(f"设备 {len(self.devices)}")
                    self._render_devices()
                    if self.selected:
                        for d in self.devices:
                            if d["serial"] == self.selected["serial"]:
                                self.selected = d
                                break
                    self.set_status(f"扫描完成，发现 {len(self.devices)} 台设备")
                elif kind == "adb_output":
                    cmd, out, code = data
                    self.adb_output.delete("1.0", "end")
                    self.adb_output.insert("end", f"$ adb shell {cmd}\n{'-' * 60}\n{out}\n")
                    self.set_status(f"命令执行完成 (退出码 {code})")
                elif kind == "adb_done":
                    msg, code, out = data
                    self.set_status(msg if code == 0 else f"{msg}（失败）")
                elif kind == "brightness_done":
                    self.set_status(data)
                elif kind == "transfer_progress":
                    done, total, count, total_count, label = data
                    percent = int(done * 100 / total) if total else (100 if count else 0)
                    self.transfer_progress_var.set(max(0, min(100, percent)))
                    if total:
                        size_text = (f"{done / 1048576:.1f}/{total / 1048576:.1f} MB · "
                                     f"{count}/{total_count} 个文件")
                    else:
                        size_text = f"{count}/{total_count} 个空目录"
                    self.transfer_status_var.set(f"{label} · {size_text}")
                elif kind == "file_sent":
                    ok, name, destination, out = data
                    self.transfer_cancel_btn.configure(state="disabled")
                    self.transfer_proc = None
                    if ok:
                        self.transfer_progress_var.set(100)
                        self.transfer_status_var.set(f"已发送 {name}")
                        self.set_status(f"已发送 {name} → {destination}")
                        messagebox.showinfo("发送成功",
                                            f"已发送到手机:\n{destination}", parent=self)
                    else:
                        self.transfer_progress_var.set(0)
                        if out == "传输已取消":
                            self.transfer_status_var.set("传输已取消")
                            self.set_status("传输已取消")
                        else:
                            self.transfer_status_var.set("发送失败")
                            self.set_status(f"发送失败: {name}")
                            messagebox.showerror("发送失败",
                                                 f"发送失败:\n{out[:600]}", parent=self)
                elif kind == "status":
                    self.set_status(data)
                elif kind == "install_conflict":
                    apk, pkg, out = data
                    detail = (out or "")[:600]
                    hint = (f"\n\n冲突应用包名：{pkg}" if pkg else "")
                    if messagebox.askyesno(
                            "签名冲突",
                            "安装失败：设备已安装同名应用，但签名与新 APK 不同，无法覆盖。\n\n"
                            "这是 Android 系统限制，必须卸载旧版才能安装新版本。\n"
                            f"{hint}\n\n{detail}\n\n"
                            "是否卸载旧版后重新安装？（旧版应用数据会被清除）",
                            parent=self):
                        if not pkg:
                            messagebox.showwarning("提示", "未能自动识别冲突包名，请用「应用列表 → 卸载选中」手动卸载后重试", parent=self)
                        else:
                            threading.Thread(target=self.reinstall_worker,
                                             args=(apk, pkg), daemon=True).start()
                    else:
                        self.set_status("已取消安装")
                elif kind == "toast":
                    title, out = data
                    self.set_status(title)
                    messagebox.showinfo(title, out[:1000], parent=self)
                elif kind == "wifi_prompt":
                    addr = data
                    if messagebox.askyesno("无线连接", f"设备 TCP/IP 模式已开启\n地址: {addr}\n\n是否立即连接？", parent=self):
                        code, out = adb(["connect", addr], timeout=30)
                        messagebox.showinfo("结果", out or ("连接成功" if code == 0 else "连接失败"), parent=self)
                        self.refresh_devices()
                elif kind == "scan_progress":
                    done, total, dlg, pb, prog_var = data
                    try:
                        pb["value"] = done
                        prog_var.set(f"扫描中... {done}/{total}")
                    except Exception:
                        pass
                elif kind == "scan_result":
                    hosts, dlg, lst, btn_scan, prog_var = data
                    try:
                        btn_scan.configure(state="normal")
                        if not dlg.winfo_exists():
                            continue
                        if hosts:
                            for h in hosts:
                                lst.insert("end", h)
                            prog_var.set(f"扫描完成，发现 {len(hosts)} 台设备（双击连接）")
                            self.set_status(f"WiFi 扫描完成，发现 {len(hosts)} 个开放设备")
                        else:
                            prog_var.set("扫描完成，未发现设备。请确认手机已开启无线调试。")
                            self.set_status("WiFi 扫描完成，未发现设备")
                    except Exception:
                        pass
                elif kind == "connect_result":
                    ok, ip, out, dlg, prog_var = data
                    # 对话框可能已被关闭，做空值保护
                    dlg_alive = dlg is not None
                    try:
                        dlg_alive = dlg_alive and dlg.winfo_exists()
                    except Exception:
                        dlg_alive = False
                    if ok:
                        if prog_var is not None:
                            try:
                                prog_var.set(f"已连接 {ip}")
                            except Exception:
                                pass
                        self.set_status(f"已连接 {ip}")
                        kwargs = {"parent": dlg} if dlg_alive else {}
                        try:
                            messagebox.showinfo("连接成功", f"已连接设备:\n{ip}\n\n{out.strip()}", **kwargs)
                        except Exception:
                            messagebox.showinfo("连接成功", f"已连接设备:\n{ip}")
                        if dlg_alive:
                            try:
                                dlg.destroy()
                            except Exception:
                                pass
                        # 延迟刷新，确保 adb 设备状态已同步
                        self.after(500, self.refresh_devices)
                    else:
                        if prog_var is not None:
                            try:
                                prog_var.set(f"连接失败: {ip}")
                            except Exception:
                                pass
                        self.set_status(f"连接失败: {ip}")
                        kwargs = {"parent": dlg} if dlg_alive else {}
                        detail = (f"无法连接 {ip}\n\n{out.strip()}\n\n"
                                  "请确认：\n"
                                  "1. 手机已开启「无线调试」或已执行 adb tcpip 5555\n"
                                  "2. 手机与电脑在同一 WiFi\n"
                                  "3. IP 地址正确（可在手机 WiFi 设置中查看）")
                        try:
                            messagebox.showerror("连接失败", detail, **kwargs)
                        except Exception:
                            messagebox.showerror("连接失败", detail)
                elif kind == "mirror_started":
                    if hasattr(self, "start_btn"):
                        try:
                            self.start_btn.configure(text="●  投屏运行中")
                        except Exception:
                            pass
                elif kind == "mirror_stopped":
                    if hasattr(self, "start_btn"):
                        try:
                            self.start_btn.configure(text="▶  开始投屏")
                        except Exception:
                            pass
        except queue.Empty:
            pass
        self.after(150, self._poll_queue)

    def on_close(self):
        if self.mirror_proc and self.mirror_proc.poll() is None:
            try:
                self.mirror_proc.terminate()
            except Exception:
                pass
        save_config(self.cfg)
        self.destroy()


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
