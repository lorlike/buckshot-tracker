"""tkinter 悬浮窗界面 + config.json 读写 + Win32 全局热键 + 鼠标穿透/DPI 辅助。

窗口特性：
- 无边框（overrideredirect）、置顶、半透明深色主题、拖动标题栏移动。
- 「鼠标穿透」开关（WS_EX_LAYERED | WS_EX_TRANSPARENT）；穿透时只能靠全局热键操作。
- 日志区可折叠；位置/大小/折叠状态/穿透状态保存到 config.json。
- 透视开关每次启动固定为关，直接改同进程内采样线程的共享状态（不读 config.json）。

config.json：文件不存在或损坏时回落到默认值；未知字段丢弃；类型不合法时保留默认值。

全局热键：RegisterHotKey 注册的热键会把 WM_HOTKEY 投递到注册它的线程的消息队列，所以这里用
一个独立线程跑 GetMessage 循环，把触发的动作名放进队列，由 GUI 线程 poll() 取走。

鼠标穿透：Tk 在 Windows 上把顶层窗口包了一层 wrapper HWND：winfo_id() 是内层窗口，
GetParent(winfo_id()) 是真正带 WS_EX_LAYERED（-alpha 生效处）的顶层 wrapper。
所以两层的 ex-style 都要处理，判定时看 wrapper。
"""

from __future__ import annotations

import copy
import ctypes
import json
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from pathlib import Path
from tkinter import font as tkfont
from typing import Any, Callable, Optional

from .memory import (
    BLANK,
    CONNECTION_CONNECTED,
    CONNECTION_DISCONNECTED,
    CONNECTION_LABELS,
    CONNECTION_WAITING,
    LIVE,
    MemorySource,
    connection_label,
)
from .tracker import (
    KIND_LABEL,
    PHASE_LABEL,
    UNKNOWN_LABEL,
    TrackerError,
    TrackerSession,
    ViewState,
)

# =========================================================================== 配置（config.json）
DEFAULT_HOTKEYS: dict[str, str] = {
    "click_through": "F9",
    "toggle_visible": "F10",
    "esp": "F11",
    "quit": "F12",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "hotkeys": DEFAULT_HOTKEYS,
    "window": {
        "x": 60,
        "y": 60,
        "width": 360,
        "height": 570,
        "log_expanded": True,
        "click_through": False,
        "alpha": 0.94,
    },
    "poll_hz": 10,
    "stale_seconds": 3.0,
}


def is_frozen() -> bool:
    """是否由 PyInstaller 等打包器运行（单文件 exe 的 __file__ 在临时解包目录）。"""
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """源码运行取仓库根目录；打包运行取 exe 所在目录（不写进临时解包目录）。"""
    if is_frozen():
        return Path(sys.executable).absolute().parent
    # 不用 resolve()：仓库目录可能是 junction / 符号链接，resolve() 会跳到真实路径
    return Path(__file__).absolute().parent.parent


def default_config_path() -> Path:
    return app_dir() / "config.json"


def default_diagnose_path() -> Path:
    return app_dir() / "diagnose.txt"


def _coerce(default: Any, value: Any) -> Any:
    """按默认值的类型清洗用户值；不合法就返回默认值。"""
    if isinstance(default, dict):
        if not isinstance(value, dict):
            return copy.deepcopy(default)
        out = copy.deepcopy(default)
        for key, sub_default in default.items():
            if key in value:
                out[key] = _coerce(sub_default, value[key])
        return out
    if isinstance(default, bool):
        return value if isinstance(value, bool) else default
    if isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return int(value)
    if isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return float(value)
    if isinstance(default, str):
        return value if isinstance(value, str) else default
    return value


def merge_config(override: Any) -> dict[str, Any]:
    """把 override 合并进默认配置（只保留默认配置里出现的键）。"""
    return _coerce(DEFAULT_CONFIG, override if isinstance(override, dict) else {})


def load_config(path: Optional[Path | str] = None) -> dict[str, Any]:
    config_path = Path(path) if path is not None else default_config_path()
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return copy.deepcopy(DEFAULT_CONFIG)
    return merge_config(raw)


def save_config(config: dict[str, Any], path: Optional[Path | str] = None) -> None:
    """先写 .tmp 再原子替换，避免写坏 config.json。"""
    config_path = Path(path) if path is not None else default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = config_path.with_name(config_path.name + ".tmp")
    payload = json.dumps(merge_config(config), ensure_ascii=False, indent=2)
    tmp_path.write_text(payload + "\n", encoding="utf-8")
    os.replace(tmp_path, config_path)


# =========================================================================== Win32 窗口样式
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.GetWindowLongPtrW.argtypes = (wintypes.HWND, ctypes.c_int)
_user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
_user32.GetParent.restype = wintypes.HWND
_user32.GetParent.argtypes = (wintypes.HWND,)


def toplevel_hwnds(widget) -> list[int]:
    """返回 Tk 顶层窗口对应的 HWND 列表（内层 + wrapper），wrapper 在最后。"""
    hwnd = int(widget.winfo_id())
    out = [hwnd]
    parent = _user32.GetParent(hwnd)
    if parent:
        out.append(int(parent))
    return out


def get_ex_style(hwnd: int) -> int:
    return int(_user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))


def set_click_through(widget, enabled: bool) -> bool:
    """给 Tk 顶层窗口加/去掉 WS_EX_LAYERED|WS_EX_TRANSPARENT。返回是否全部设置成功。"""
    ok = True
    for hwnd in toplevel_hwnds(widget):
        ex = get_ex_style(hwnd)
        if enabled:
            new = ex | WS_EX_LAYERED | WS_EX_TRANSPARENT
        else:
            new = ex & ~WS_EX_TRANSPARENT
        if new == ex:
            continue
        ctypes.set_last_error(0)
        result = _user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, new)
        if result == 0 and ctypes.get_last_error() != 0:
            ok = False
    return ok


def is_click_through(widget) -> bool:
    """wrapper（或内层）带 WS_EX_TRANSPARENT 即视为穿透。"""
    return any(get_ex_style(hwnd) & WS_EX_TRANSPARENT for hwnd in toplevel_hwnds(widget))


def enable_dpi_awareness() -> bool:
    """让浮窗在高 DPI 屏上清晰（像素级字体 + 像素级画布保持一致）。"""
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness(1)  # PROCESS_SYSTEM_DPI_AWARE
        return True
    except (OSError, AttributeError):
        pass
    try:
        return bool(_user32.SetProcessDPIAware())
    except (OSError, AttributeError):
        return False


# =========================================================================== 全局热键
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_MOD_NAMES = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "super": MOD_WIN,
    "meta": MOD_WIN,
}

NAMED_KEYS: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "num0": 0x60,
    "num1": 0x61,
    "num2": 0x62,
    "num3": 0x63,
    "num4": 0x64,
    "num5": 0x65,
    "num6": 0x66,
    "num7": 0x67,
    "num8": 0x68,
    "num9": 0x69,
    "multiply": 0x6A,
    "add": 0x6B,
    "subtract": 0x6D,
    "decimal": 0x6E,
    "divide": 0x6F,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "`": 0xC0,
    "oem3": 0xC0,
    "-": 0xBD,
    "minus": 0xBD,
    "=": 0xBB,
    "plus": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
}

_FKEY_RE = re.compile(r"^f([1-9]|1[0-9]|2[0-4])$")


def parse_hotkey(spec: str) -> tuple[int, int]:
    """把 "F1" / "ctrl+shift+1" 解析成 (modifiers, virtual-key)。非法时抛 ValueError。"""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError(f"空热键：{spec!r}")
    mods = 0
    key: Optional[str] = None
    for raw_part in spec.split("+"):
        part = raw_part.strip().lower()
        if not part:
            continue
        if part in _MOD_NAMES:
            mods |= _MOD_NAMES[part]
            continue
        if key is not None:
            raise ValueError(f"热键只能包含一个主按键：{spec}")
        key = part
    if key is None:
        raise ValueError(f"热键缺少主按键：{spec}")

    vk = NAMED_KEYS.get(key)
    if vk is None:
        match = _FKEY_RE.match(key)
        if match:
            vk = 0x70 + int(match.group(1)) - 1
        elif len(key) == 1 and key.isalnum() and key.isascii():
            vk = ord(key.upper())
        else:
            raise ValueError(f"未知按键：{key}（来自 {spec}）")
    return mods, vk


def format_hotkey(spec: str) -> str:
    """规范成用于界面显示的形式，如 "ctrl+shift+f1" → "Ctrl+Shift+F1"。"""
    try:
        parse_hotkey(spec)
    except ValueError:
        return str(spec)
    parts = [p.strip() for p in spec.split("+") if p.strip()]
    out: list[str] = []
    for part in parts:
        low = part.lower()
        if low in _MOD_NAMES:
            out.append({"ctrl": "Ctrl", "control": "Ctrl", "alt": "Alt", "shift": "Shift"}.get(low, "Win"))
        elif _FKEY_RE.match(low) or len(low) == 1:
            out.append(low.upper())
        else:
            out.append(part.capitalize())
    return "+".join(out)


class HotkeyListener:
    """在独立线程注册并监听全局热键。触发的动作名进入队列，由 GUI 线程 poll() 取走。

    fallbacks：动作名 -> 备用写法列表；主热键被占用/写法非法时依次尝试。
    """

    def __init__(self, bindings: dict[str, str], fallbacks: Optional[dict[str, list[str]]] = None):
        self.bindings = dict(bindings)
        self.fallbacks = {action: list(specs) for action, specs in (fallbacks or {}).items()}
        self.failures: dict[str, str] = {}
        self.registered: dict[str, str] = {}
        self.fallback_used: dict[str, str] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._thread_id: int = 0
        self._ready = threading.Event()
        self._stopped = threading.Event()

    # ------------------------------------------------------------------ 生命周期
    def start(self, timeout: float = 2.0) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="hotkey-listener", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)

    def stop(self, timeout: float = 1.0) -> None:
        if self._thread is None:
            return
        if self._thread_id:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostThreadMessageW.argtypes = (
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_size_t,
                ctypes.c_ssize_t,
            )
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        self._thread.join(timeout)
        self._thread = None

    def poll(self) -> list[str]:
        """取走自上次 poll 以来触发的动作名（按触发顺序）。"""
        actions: list[str] = []
        while True:
            try:
                actions.append(self._queue.get_nowait())
            except queue.Empty:
                return actions

    # ------------------------------------------------------------------ 线程主体
    def _run(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = (
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        )
        user32.GetMessageW.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = (
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        )
        user32.PeekMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        msg = wintypes.MSG()
        # 先创建线程消息队列，保证 stop() 的 PostThreadMessage 能送达
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
        self._thread_id = int(kernel32.GetCurrentThreadId())

        hotkey_ids: dict[int, str] = {}
        next_id = 0
        for action, spec in self.bindings.items():
            if not (isinstance(spec, str) and spec.strip()):
                continue  # 空热键 = 不绑定（也不尝试备用键）
            candidates = [spec]
            candidates += [alt for alt in self.fallbacks.get(action, []) if alt not in candidates]
            last_error: Optional[str] = None
            for candidate in candidates:
                try:
                    mods, vk = parse_hotkey(candidate)
                except ValueError as exc:
                    last_error = str(exc)
                    continue
                candidate_id = next_id + 1
                if user32.RegisterHotKey(None, candidate_id, mods | MOD_NOREPEAT, vk):
                    next_id = candidate_id
                    hotkey_ids[candidate_id] = action
                    self.registered[action] = candidate
                    if candidate != spec:
                        self.fallback_used[action] = candidate
                    last_error = None
                    break
                last_error = f"{candidate} 注册失败（可能已被其他程序占用）"
            if last_error is not None:
                self.failures[action] = last_error
        self._ready.set()

        try:
            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret == 0 or ret == -1:
                    break
                if msg.message == WM_HOTKEY:
                    action = hotkey_ids.get(int(msg.wParam))
                    if action is not None:
                        self._queue.put(action)
        finally:
            for hotkey_id in list(hotkey_ids):
                user32.UnregisterHotKey(None, hotkey_id)
            hotkey_ids.clear()
            self.registered.clear()
            self._stopped.set()


# =========================================================================== tkinter 悬浮窗
# --------------------------------------------------------------------------- 主题
BG = "#0f1115"
PANEL = "#171a21"
PANEL_HI = "#222836"
BORDER = "#2f3747"
FG = "#e9edf5"
MUTED = "#8b95a8"
DIM = "#5b6472"
LIVE_COLOR = "#e5484d"
BLANK_COLOR = "#3b82f6"
UNKNOWN_COLOR = "#4b5563"
ACCENT = "#f5b942"
WARN = "#fb923c"
OK_COLOR = "#4ade80"
EVENT_COLOR = "#7dd3fc"

SLOT_SIZE = 22
SLOT_GAP = 6
SLOTS_PER_ROW = 12
SLOT_ORIGIN = 3
MAX_LOG_LINES = 400
LOG_WIDGET_LINES = 4
CHAMBER_HOVER_HINT = "左键=实弹 · 右键=空包弹（同键再点取消）"

LOG_TAG_COLORS = {
    "action": FG,
    "event": EVENT_COLOR,
    "sync": OK_COLOR,
    "system": MUTED,
    "warn": WARN,
}

HELP_ITEMS = (
    ("esp", "透视开关"),
    ("click_through", "鼠标穿透"),
    ("toggle_visible", "显示/隐藏"),
    ("quit", "退出"),
)

# 主热键被其他程序占用时的备用键（只对关键动作生效）
HOTKEY_FALLBACKS = {
    "esp": ["ctrl+alt+e"],
    "click_through": ["ctrl+alt+F9"],
    "toggle_visible": ["ctrl+alt+F10"],
    "quit": ["ctrl+alt+F12", "ctrl+q"],
}


def pick_font_family(root: tk.Misc) -> str:
    families = set(tkfont.families(root))
    for name in ("Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", "SimHei"):
        if name in families:
            return name
    try:
        return str(tkfont.nametofont("TkDefaultFont").actual("family"))
    except tk.TclError:
        return "TkDefaultFont"


def slot_pos_at(x: float, y: float) -> int:
    """弹序条画布坐标 (x, y) 对应的位置序号（1-based，1 = 下一发）。"""
    column = max(0, int((x - SLOT_ORIGIN) // (SLOT_SIZE + SLOT_GAP)))
    row = max(0, int((y - SLOT_ORIGIN) // (SLOT_SIZE + SLOT_GAP)))
    return row * SLOTS_PER_ROW + column + 1


# --------------------------------------------------------------------------- 主窗口


class OverlayApp:
    def __init__(
        self,
        root: tk.Tk,
        config: dict,
        session: TrackerSession,
        source: MemorySource,
        config_path: Optional[Path] = None,
    ):
        self.root = root
        self.config = config
        self.session = session
        self.source = source
        self.config_path = Path(config_path) if config_path is not None else default_config_path()

        win = config["window"]
        self.x = int(win["x"])
        self.y = int(win["y"])
        self.width = max(300, int(win["width"]))
        self.height = max(320, int(win["height"]))
        self.log_expanded = bool(win["log_expanded"])
        self.click_through = bool(win["click_through"])
        # 透视开关：每次启动固定为关（不读 config），直接通知同进程内的采样线程
        self.esp_on = False
        self.hidden = False
        self._chamber_hover = False

        self.hotkey_labels = {action: format_hotkey(spec) for action, spec in config["hotkeys"].items()}
        self.poll_ms = max(20, int(round(1000 / max(1, int(config["poll_hz"])))))

        self._closing = False
        self._hint_override: Optional[tuple[str, str, float]] = None
        self._last_log_seq = 0
        self._chamber_signature = None
        self._status_text = ""
        self._after_id: Optional[str] = None
        self._drag_offset = (0, 0)
        self.hotkeys: Optional[HotkeyListener] = None

        self.font_family = pick_font_family(root)
        self.font_title = (self.font_family, -15, "bold")
        self.font_body = (self.font_family, -12)
        self.font_small = (self.font_family, -11)
        self.font_stat = (self.font_family, -24, "bold")
        self.font_slot = (self.font_family, -11, "bold")

        self._setup_root()
        self._build_widgets()
        self._bind_drag()
        self._apply_initial_layout()

    # ------------------------------------------------------------------ 构建：窗口
    def _setup_root(self) -> None:
        root = self.root
        root.overrideredirect(True)
        root.configure(bg=BG)
        try:
            root.attributes("-topmost", True)
            root.attributes("-alpha", float(self.config["window"]["alpha"]))
        except tk.TclError:
            pass
        root.protocol("WM_DELETE_WINDOW", self._quit)
        root.columnconfigure(0, weight=1)

    def _build_widgets(self) -> None:
        root = self.root
        # ---- 顶栏
        self.header = tk.Frame(root, bg=PANEL_HI)
        self.header.grid(row=0, column=0, sticky="ew")
        self.status_dot = tk.Canvas(
            self.header, width=12, height=12, bg=PANEL_HI, highlightthickness=0, bd=0
        )
        self.status_dot.pack(side=tk.LEFT, padx=(8, 4), pady=6)
        self._status_dot_item = self.status_dot.create_oval(2, 2, 10, 10, fill=MUTED, outline="")
        self.status_label = tk.Label(
            self.header,
            text=CONNECTION_LABELS[CONNECTION_DISCONNECTED],
            bg=PANEL_HI,
            fg=FG,
            font=self.font_small,
        )
        self.status_label.pack(side=tk.LEFT)

        self.close_button = self._header_button(self.header, "✕", self._quit, width=2)
        self.close_button.pack(side=tk.RIGHT, padx=(2, 6))
        self.log_button = self._header_button(self.header, "日志", self._toggle_log, width=5)
        self.log_button.pack(side=tk.RIGHT, padx=2)
        self.ct_button = self._header_button(self.header, "穿透 关", self._toggle_click_through, width=7)
        self.ct_button.pack(side=tk.RIGHT, padx=2)
        self.esp_button = self._header_button(self.header, "透视 关", self._toggle_esp, width=7)
        self.esp_button.pack(side=tk.RIGHT, padx=2)

        # ---- 主体
        self.body = tk.Frame(root, bg=BG)
        self.body.grid(row=1, column=0, sticky="ew")

        info_row = tk.Frame(self.body, bg=BG)
        info_row.pack(fill=tk.X, padx=8, pady=(5, 3))
        self.title_label = tk.Label(info_row, text="恶魔轮盘记牌器", bg=BG, fg=FG, font=self.font_title)
        self.title_label.pack(side=tk.LEFT)
        self.info_row = info_row
        self.round_label = tk.Label(info_row, text="", bg=BG, fg=MUTED, font=self.font_small)
        self.round_label.pack(side=tk.RIGHT)

        # ---- 统计
        stats = tk.Frame(self.body, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        stats.pack(fill=tk.X, padx=8, pady=(0, 5))
        for col in range(3):
            stats.columnconfigure(col, weight=1, uniform="stat")
        self.stat_live = self._stat_block(stats, 0, "剩余实弹", LIVE_COLOR)
        self.stat_blank = self._stat_block(stats, 1, "剩余空包弹", BLANK_COLOR)
        self.stat_total = self._stat_block(stats, 2, "剩余总数", FG)

        # ---- 概率
        prob_box = tk.Frame(self.body, bg=BG)
        prob_box.pack(fill=tk.X, padx=8, pady=(0, 5))
        prob_top = tk.Frame(prob_box, bg=BG)
        prob_top.pack(fill=tk.X)
        tk.Label(prob_top, text="下一发实弹概率", bg=BG, fg=MUTED, font=self.font_small).pack(side=tk.LEFT)
        self.prob_label = tk.Label(prob_top, text="—", bg=BG, fg=FG, font=self.font_body)
        self.prob_label.pack(side=tk.RIGHT)
        self.prob_canvas = tk.Canvas(
            prob_box, height=12, bg=PANEL, highlightthickness=0, bd=0, width=max(self.width - 18, 100)
        )
        self.prob_canvas.pack(fill=tk.X, pady=(3, 0))

        # ---- 弹序条
        chamber_box = tk.Frame(self.body, bg=BG)
        chamber_box.pack(fill=tk.X, padx=8, pady=(0, 5))
        chamber_top = tk.Frame(chamber_box, bg=BG)
        chamber_top.pack(fill=tk.X)
        self.chamber_caption = tk.Label(chamber_top, text="", bg=BG, fg=MUTED, font=self.font_small)
        self.chamber_caption.pack(side=tk.LEFT)
        self.chamber_canvas = tk.Canvas(
            chamber_box, height=30, bg=PANEL, highlightthickness=1, highlightbackground=BORDER, bd=0,
            width=max(self.width - 18, 100), cursor="hand2",
        )
        self.chamber_canvas.pack(fill=tk.X, pady=(3, 0))
        self.chamber_canvas.bind("<Button-1>", self._on_chamber_click)
        self.chamber_canvas.bind("<Button-3>", self._on_chamber_right_click)
        self.chamber_canvas.bind("<Enter>", self._on_chamber_enter)
        self.chamber_canvas.bind("<Leave>", self._on_chamber_leave)
        tk.Label(
            chamber_box,
            text="左键=实弹 · 右键=空包弹（同键再点取消） · 红=实弹 蓝=空包弹 灰=未知 · 金框=下一发",
            bg=BG,
            fg=DIM,
            font=self.font_small,
        ).pack(anchor="w", pady=(2, 0))

        # ---- 提示行
        self.hint_label = tk.Label(
            self.body,
            text="",
            bg=BG,
            fg=MUTED,
            font=self.font_small,
            wraplength=self.width - 20,
            justify=tk.LEFT,
            anchor="w",
        )
        self.hint_label.pack(fill=tk.X, padx=8, pady=(0, 2))

        # ---- 日志
        self.log_frame = tk.Frame(root, bg=BG)
        self.log_frame.grid(row=2, column=0, sticky="nsew")
        self.log_text = tk.Text(
            self.log_frame,
            height=LOG_WIDGET_LINES,
            bg="#0c0e12",
            fg=FG,
            font=self.font_small,
            relief=tk.FLAT,
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            wrap="word",
            padx=6,
            pady=4,
            state=tk.DISABLED,
            cursor="arrow",
        )
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(8, 0), pady=(0, 4))
        scrollbar = tk.Scrollbar(
            self.log_frame,
            command=self.log_text.yview,
            bg=PANEL,
            troughcolor=BG,
            activebackground=MUTED,
            relief=tk.FLAT,
            bd=0,
            width=10,
            highlightthickness=0,
        )
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y, padx=(0, 6), pady=(0, 4))
        self.log_text.configure(yscrollcommand=scrollbar.set)
        for kind, color in LOG_TAG_COLORS.items():
            self.log_text.tag_configure(kind, foreground=color)
        self.log_text.bind("<MouseWheel>", self._on_log_wheel)

        # ---- 底栏
        self.footer_label = tk.Label(
            root,
            text=self._footer_text(),
            bg=BG,
            fg=DIM,
            font=self.font_small,
            wraplength=max(self.width - 16, 200),
            justify=tk.LEFT,
            anchor="w",
        )
        self.footer_label.grid(row=3, column=0, sticky="ew", padx=8, pady=(0, 4))
        self.footer_label.bind("<Button-3>", self._show_help)

        self._update_ct_button()
        self._update_esp_button()
        self._update_log_button()

    def _header_button(self, parent, text: str, command: Callable[[], None], width: int = 4) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=command,
            width=width,
            bg=PANEL_HI,
            fg=MUTED,
            activebackground=BORDER,
            activeforeground=FG,
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            font=self.font_small,
            pady=2,
            cursor="hand2",
        )

    def _stat_block(self, parent, column: int, caption: str, color: str) -> tk.Label:
        box = tk.Frame(parent, bg=PANEL)
        box.grid(row=0, column=column, sticky="ew", pady=2)
        value = tk.Label(box, text="0", bg=PANEL, fg=color, font=self.font_stat)
        value.pack()
        tk.Label(box, text=caption, bg=PANEL, fg=MUTED, font=self.font_small).pack()
        return value

    def _bind_drag(self) -> None:
        for widget in (self.header, self.status_label, self.status_dot, self.title_label, self.info_row, self.footer_label):
            widget.bind("<Button-1>", self._drag_start, add="+")
            widget.bind("<B1-Motion>", self._drag_move, add="+")

    def _drag_start(self, event) -> None:
        self._drag_offset = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _drag_move(self, event) -> None:
        dx, dy = self._drag_offset
        self.x = event.x_root - dx
        self.y = event.y_root - dy
        self.root.geometry(f"+{self.x}+{self.y}")

    # ------------------------------------------------------------------ 布局
    def _apply_initial_layout(self) -> None:
        self.root.update_idletasks()
        if self.log_expanded:
            self.root.rowconfigure(2, weight=1)
            self.height = max(self.height, self.root.winfo_reqheight())
        else:
            self.log_frame.grid_remove()
            self.root.rowconfigure(2, weight=0)
            self.height = self.root.winfo_reqheight()
        self.root.geometry(f"{self.width}x{self.height}+{self.x}+{self.y}")

    def _toggle_log(self) -> None:
        self.log_expanded = not self.log_expanded
        if self.log_expanded:
            self.log_frame.grid()
            self.root.rowconfigure(2, weight=1)
        else:
            self.log_frame.grid_remove()
            self.root.rowconfigure(2, weight=0)
        self._update_log_button()
        self.root.update_idletasks()
        required = self.root.winfo_reqheight()
        self.height = max(self.height, required) if self.log_expanded else required
        self.root.geometry(f"{self.width}x{self.height}+{self.x}+{self.y}")
        if self.log_expanded:
            self.log_text.see(tk.END)

    def _footer_text(self) -> str:
        parts = []
        for action, label in (
            ("esp", "透视"),
            ("click_through", "穿透"),
            ("toggle_visible", "显隐"),
            ("quit", "退出"),
        ):
            hotkey = self.hotkey_labels.get(action)
            parts.append(f"{hotkey} {label}" if hotkey else label)
        return " · ".join(parts) + " · 右键查看热键"

    def _help_text(self) -> str:
        parts = []
        for action, label in HELP_ITEMS:
            hotkey = self.hotkey_labels.get(action)
            if hotkey:
                parts.append(f"{hotkey} {label}")
        return (
            " · ".join(parts)
            + "（热键可在 config.json 修改；弹序条左键=实弹 右键=空包弹）"
        )

    def _update_footer(self) -> None:
        self.footer_label.configure(text=self._footer_text())

    def _update_log_button(self) -> None:
        self.log_button.configure(text="日志▾" if self.log_expanded else "日志▸")

    def _update_ct_button(self) -> None:
        self.ct_button.configure(
            text="穿透 开" if self.click_through else "穿透 关",
            fg=ACCENT if self.click_through else MUTED,
        )

    def _update_esp_button(self) -> None:
        self.esp_button.configure(
            text="透视 开" if self.esp_on else "透视 关",
            fg=ACCENT if self.esp_on else MUTED,
        )
        mode = "透视开" if self.esp_on else "透视关"
        self.chamber_caption.configure(text=f"弹序 · {mode}（左键=实弹 右键=空包弹）")

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        self.root.update()
        # 默认关：启动时把透视状态同步给同进程内的采样线程
        self.source.set_esp(self.esp_on)
        if self.click_through:
            set_click_through(self.root, True)
            self._update_ct_button()
            self._flash_hint("鼠标穿透已开启：按 F9 关闭", ACCENT, 4.0)
        self._start_hotkeys()
        self._refresh()
        self._apply_initial_layout()
        self._after_id = self.root.after(self.poll_ms, self._tick)

    def _start_hotkeys(self) -> None:
        listener = HotkeyListener(self.config["hotkeys"], HOTKEY_FALLBACKS)
        listener.start()
        self.hotkeys = listener
        for action, used in listener.fallback_used.items():
            self.hotkey_labels[action] = format_hotkey(used)
            self.session.state.log_note(
                "warn", f"热键 {action} 被占用，已改用 {format_hotkey(used)}（可在 config.json 修改）"
            )
        self._update_footer()
        for action, message in listener.failures.items():
            self.session.state.log_note("warn", f"热键注册失败（{action}）：{message}")
        if listener.fallback_used:
            action, used = next(iter(listener.fallback_used.items()))
            self._flash_hint(f"热键被占用：{action} 已改用 {format_hotkey(used)}", WARN, 5.0)
        elif listener.failures:
            first = next(iter(listener.failures.values()))
            self._flash_hint(f"热键注册失败：{first}（可在 config.json 换键）", WARN, 5.0)

    def _tick(self) -> None:
        if self._closing:
            return
        try:
            status = self.source.status()
            self.session.update_connection(status.phase, status.pid)
            state = self.source.latest_state()
            self.session.update_auto(state)
            self._drain_hotkeys()
            if self._closing:
                return
            self._refresh()
        except Exception as exc:  # 界面不能因单次异常停摆
            self._flash_hint(f"内部错误：{exc}", WARN, 3.0)
        if not self._closing:
            self._after_id = self.root.after(self.poll_ms, self._tick)

    def _drain_hotkeys(self) -> None:
        if self.hotkeys is None:
            return
        for action in self.hotkeys.poll():
            if self._closing:
                return
            self._dispatch(action)

    def _quit(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        self._save_state()
        if self.hotkeys is not None:
            self.hotkeys.stop()
            self.hotkeys = None
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _save_state(self) -> None:
        try:
            self.x = self.root.winfo_x()
            self.y = self.root.winfo_y()
            if self.log_expanded and self.root.winfo_height() > 100:
                self.height = self.root.winfo_height()
        except tk.TclError:
            pass
        window = self.config["window"]
        window["x"] = int(self.x)
        window["y"] = int(self.y)
        window["width"] = int(self.width)
        window["height"] = int(self.height)
        window["log_expanded"] = bool(self.log_expanded)
        window["click_through"] = bool(self.click_through)
        try:
            save_config(self.config, self.config_path)
        except OSError as exc:
            print(f"保存 config.json 失败：{exc}")

    # ------------------------------------------------------------------ 刷新
    def _refresh(self, now: Optional[float] = None) -> None:
        if self._closing:
            return
        now = time.time() if now is None else now
        status = self.source.status()
        view = self.session.snapshot(now)

        if status.phase == CONNECTION_WAITING:
            self._set_status(connection_label(CONNECTION_WAITING), ACCENT)
        elif view.connected or status.phase == CONNECTION_CONNECTED:
            self._set_status(connection_label(CONNECTION_CONNECTED), OK_COLOR)
        else:
            self._set_status(connection_label(CONNECTION_DISCONNECTED), MUTED)

        phase_text = PHASE_LABEL.get(view.phase, "未知")
        self.round_label.configure(
            text=f"回合 #{view.round_id} · 初始 {view.initial_live} 实/{view.initial_blank} 空 · {phase_text}"
        )
        self.stat_live.configure(text=str(view.remaining_live))
        self.stat_blank.configure(text=str(view.remaining_blank))
        self.stat_total.configure(text=str(view.total_remaining))
        self.prob_label.configure(text=self._probability_text(view))
        self._draw_probability(view)
        self._draw_chamber(view)
        self._update_hint(view, now)
        self._append_logs(view.log)
        if not self.log_expanded:
            # 折叠日志时窗口高度贴合内容（弹序条换行会让内容变高）
            self.root.update_idletasks()
            required = self.root.winfo_reqheight()
            if abs(required - self.height) > 4:
                self.height = required
                self.root.geometry(f"{self.width}x{self.height}+{self.x}+{self.y}")

    def _set_status(self, text: str, dot_color: str) -> None:
        if text != self._status_text:
            self._status_text = text
            self.status_label.configure(text=text)
        self.status_dot.itemconfigure(self._status_dot_item, fill=dot_color)

    @staticmethod
    def _probability_text(view: ViewState) -> str:
        probability = view.probability
        if probability is None:
            return "—"
        percent = f"{probability * 100:.1f}%"
        if view.current is not None:
            return f"{percent}（已确认{KIND_LABEL[view.current]}）"
        return f"{percent}（{view.remaining_live}/{view.total_remaining}）"

    def _draw_probability(self, view: ViewState) -> None:
        canvas = self.prob_canvas
        canvas.delete("all")
        width = max(self.width - 18, 60)
        height = 12
        canvas.create_rectangle(0, 0, width, height, fill=UNKNOWN_COLOR, outline="")
        probability = view.probability
        if probability is None:
            return
        live_width = int(round(width * probability))
        if live_width > 0:
            canvas.create_rectangle(0, 0, live_width, height, fill=LIVE_COLOR, outline="")
        if live_width < width:
            canvas.create_rectangle(live_width, 0, width, height, fill=BLANK_COLOR, outline="")

    def _draw_chamber(self, view: ViewState) -> None:
        signature = (tuple((slot.kind, slot.known) for slot in view.slots), self.width)
        if signature == self._chamber_signature:
            return
        self._chamber_signature = signature
        canvas = self.chamber_canvas
        canvas.delete("all")
        slots = view.slots
        if not slots:
            canvas.configure(height=32)
            canvas.create_text(
                max(self.width - 18, 100) // 2,
                16,
                text="（暂无子弹：等待游戏数据）",
                fill=MUTED,
                font=self.font_small,
            )
            return
        rows = (len(slots) + SLOTS_PER_ROW - 1) // SLOTS_PER_ROW
        canvas.configure(height=rows * (SLOT_SIZE + SLOT_GAP) + 6)
        for index, slot in enumerate(slots):
            row, column = divmod(index, SLOTS_PER_ROW)
            x = 3 + column * (SLOT_SIZE + SLOT_GAP)
            y = 3 + row * (SLOT_SIZE + SLOT_GAP)
            fill = {LIVE: LIVE_COLOR, BLANK: BLANK_COLOR}.get(slot.kind, UNKNOWN_COLOR)
            if slot.pos == 1:
                outline, border_width = ACCENT, 2
            elif slot.known:
                outline, border_width = FG, 2
            else:
                outline, border_width = BORDER, 1
            canvas.create_rectangle(
                x, y, x + SLOT_SIZE, y + SLOT_SIZE, fill=fill, outline=outline, width=border_width
            )
            canvas.create_text(
                x + SLOT_SIZE / 2,
                y + SLOT_SIZE / 2,
                text=str(slot.pos),
                fill=FG if (slot.known or slot.pos == 1) else "#aab3c2",
                font=self.font_slot,
            )

    def _update_hint(self, view: ViewState, now: float) -> None:
        status = self.source.status()
        text = ""
        color = MUTED
        if self._hint_override is not None and now < self._hint_override[2]:
            text, color = self._hint_override[0], self._hint_override[1]
        elif view.warnings:
            text, color = "⚠ " + view.warnings[0], WARN
        elif self._chamber_hover:
            text, color = CHAMBER_HOVER_HINT, ACCENT
        elif status.phase == CONNECTION_WAITING:
            text, color = "已连接（等待进入对局）：进入对局后同步游戏数据", MUTED
        elif view.connected:
            if view.sync_hint:
                text, color = f"✓ {view.sync_hint}", OK_COLOR
            elif self.esp_on:
                text, color = "已连接（透视开）：完整弹序 + 左键=实弹 右键=空包弹", MUTED
            else:
                text, color = "已连接（透视关）：仅剩余数量，左键=实弹 右键=空包弹", MUTED
        else:
            text, color = status.message, MUTED
        self.hint_label.configure(text=text, fg=color)

    def _flash_hint(self, text: str, color: str, seconds: float = 2.5) -> None:
        self._hint_override = (text, color, time.time() + seconds)
        if not self._closing:
            try:
                self.hint_label.configure(text=text, fg=color)
            except tk.TclError:
                pass

    def _append_logs(self, entries) -> None:
        new_entries = [entry for entry in entries if entry.seq > self._last_log_seq]
        if not new_entries:
            return
        self._last_log_seq = new_entries[-1].seq
        widget = self.log_text
        widget.configure(state=tk.NORMAL)
        for entry in new_entries:
            stamp = time.strftime("%H:%M:%S", time.localtime(entry.ts))
            widget.insert(tk.END, f"{stamp} {entry.text}\n", (entry.kind,))
        line_count = int(widget.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            widget.delete("1.0", f"{line_count - MAX_LOG_LINES}.0")
        widget.configure(state=tk.DISABLED)
        widget.see(tk.END)

    def _on_log_wheel(self, event) -> None:
        self.log_text.yview_scroll(-1 if event.delta > 0 else 1, "units")

    # ------------------------------------------------------------------ 交互
    def _on_chamber_enter(self, _event=None) -> None:
        self._chamber_hover = True
        self._refresh()

    def _on_chamber_leave(self, _event=None) -> None:
        self._chamber_hover = False
        self._refresh()

    def _on_chamber_click(self, event) -> None:
        """左键：设为实弹；已标实弹则取消。"""
        self._handle_chamber_mark(event, LIVE)

    def _on_chamber_right_click(self, event) -> None:
        """右键：设为空包弹；已标空包弹则取消。"""
        self._handle_chamber_mark(event, BLANK)

    def _handle_chamber_mark(self, event, kind: str) -> None:
        total = self.session.state.total_remaining
        if total <= 0:
            self._flash_hint("当前没有剩余子弹，无法标记", WARN)
            return
        pos = slot_pos_at(event.x, event.y)
        if not (1 <= pos <= total):
            return
        try:
            result = self.session.set_mark(pos, kind)
        except TrackerError as exc:
            self._flash_hint(str(exc), WARN)
        else:
            label = KIND_LABEL.get(result, UNKNOWN_LABEL)
            self._flash_hint(f"第 {pos} 发：{label}", ACCENT, 1.2)
        self._refresh()

    def _dispatch(self, action: str) -> None:
        if action == "esp":
            self._toggle_esp()
            return
        if action == "click_through":
            self._toggle_click_through()
            return
        if action == "toggle_visible":
            self._toggle_visible()
            return
        if action == "quit":
            self._quit()

    def _toggle_esp(self) -> None:
        self._set_esp(not self.esp_on)

    def _set_esp(self, enabled: bool) -> None:
        """切换透视：直接更新同进程内采样线程的共享状态，下一次采样即生效。"""
        self.esp_on = bool(enabled)
        self.source.set_esp(self.esp_on)
        self._update_esp_button()
        if self.esp_on:
            self.session.state.log_note("system", "透视已开启：将显示完整弹序")
            self._flash_hint("透视已开启：显示完整弹序", ACCENT, 2.5)
        else:
            self.session.state.log_note("system", "透视已关闭：弹序只显示剩余数量与标注")
            self._flash_hint("透视已关闭：仅显示剩余数量，可左右键标记", ACCENT, 2.5)
        self._refresh()

    def _toggle_click_through(self) -> None:
        self._set_click_through(not self.click_through)

    def _set_click_through(self, enabled: bool) -> None:
        ok = set_click_through(self.root, enabled)
        if not ok:
            self.click_through = False
            self._update_ct_button()
            self._flash_hint("鼠标穿透设置失败", WARN)
            return
        self.click_through = enabled
        self._update_ct_button()
        if enabled:
            through_key = self.hotkey_labels.get("click_through", "F9")
            toggle_key = self.hotkey_labels.get("toggle_visible", "F10")
            quit_key = self.hotkey_labels.get("quit", "F12")
            self._flash_hint(f"鼠标穿透已开启：{through_key} 关闭 · {toggle_key} 显隐 · {quit_key} 退出", ACCENT, 4.0)
        else:
            self._flash_hint("鼠标穿透已关闭", ACCENT, 1.5)

    def _toggle_visible(self) -> None:
        if self.hidden:
            self.root.deiconify()
            try:
                self.root.attributes("-topmost", True)
            except tk.TclError:
                pass
            self.root.lift()
            self.hidden = False
        else:
            self.root.withdraw()
            self.hidden = True

    def _show_help(self, _event=None) -> None:
        self._flash_hint(self._help_text(), ACCENT, 6.0)


# --------------------------------------------------------------------------- 入口


def run(config_path: Optional[Path | str] = None, pid: Optional[int] = None) -> int:
    """启动悬浮窗（阻塞直到退出）；退出时停掉后台采样线程并关闭进程句柄。"""
    config_file = Path(config_path) if config_path is not None else default_config_path()
    config = load_config(config_file)
    enable_dpi_awareness()
    session = TrackerSession(stale_seconds=float(config["stale_seconds"]))
    source = MemorySource(pid=pid)
    source.start()
    try:
        root = tk.Tk()
        app = OverlayApp(root, config, session, source, config_path=config_file)
        app.start()
        root.mainloop()
    finally:
        source.stop()
    return 0
