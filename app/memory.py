"""Win32 只读进程内存 + Godot 4.1.1 布局 + 状态模型 + 后台采样线程。

1. Win32 只读进程内存（ctypes，纯标准库）：只申请 PROCESS_VM_READ |
   PROCESS_QUERY_INFORMATION，能读内存、能枚举内存区域，不能写入、不能创建远程线程，
   因此不会改动游戏进程与游戏文件。打开进程后尽力探测 exe 路径/版本（读不到就跳过），
   只接受 64 位（非 WOW64）进程；进程名精确匹配 "Buckshot Roulette"，多实例时按
   Toolhelp32 快照枚举顺序取第一个并保持到它退出。
2. Godot 4.1.1（Buckshot Roulette v2.2.0.6）内存结构与 ShellSpawner 定位。所有偏移均来自
   本机 Godot 4.1.1.stable.custom_build.bd6af8e0e 的实测（decomp 源码：
   ShellSpawner.sequenceArray : Array[String]）：

   - Variant：24 字节，+0 是类型（STRING=4 / OBJECT=24 / ARRAY=28），+8 起是 16 字节数据。
     STRING 的 +8 是 String 的 CowData<char32_t> 数据指针；ARRAY 的 +8 是 ArrayPrivate*；
     OBJECT 的 +8 是 ObjectID、+16 是 Object*。
   - String 数据是 UTF-32LE、0 结尾。
   - ArrayPrivate：+0 refcount(u32)，+16 Vector<Variant> 数据指针，+24 read_only，+32 typed.type。
   - Vector 数据前面 8 字节是 CowData 头：-8 refcount(u32)，-4 size(u32)。
   - GDScriptInstance：+0x10 owner(Object*)，+0x28 members(Vector<Variant> 数据指针)。
   - Object：+0x68 script_instance(GDScriptInstance*)。

   ShellSpawner 成员槽位（按游戏脚本声明顺序）：
     index 0  = dialogue (Dialogue)
     index 2  = roundManager (RoundManager)
     index 12 = ai (DealerIntelligence)
     index 15 = tempSequence (Array[String]，整轮初始弹序，只增不减)
     index 16 = sequenceArray (Array[String]，剩余弹序，remove_at(0) 出膛)
     index 21 = seq（`seq = sequenceArray` 的别名，与 index 16 指向同一 ArrayPrivate）
   Dialogue 成员：index 2 = dialogueUI (Label，原生 String 字段 text)，index 9 = looping（正在逐字显示）。
   Label.text 偏移不硬编码：首次读取时在 Label 对象前若干 KB 内扫描指向 UTF-32 字符串的指针，
   找到后缓存该字段偏移。
3. 状态模型与采样状态机（纯逻辑，不碰 Win32、不读写文件）：RawSample → SampleDebouncer →
   ShellTracker → ShellState（round_id / initial / remaining / chamber / phase / event）。
   事件语义：round_start（新一轮，initial 取 tempSequence，取不到退回当前 sequenceArray）；
   shot / beer（sequenceArray 长度 -1）；inverter（长度不变且仅 chamber[0] 翻转，透视关时
   value 为 None）；magnifier（道具数组新增 magnifying glass，value 取 chamber[0]）；phone
   （道具数组新增 burner phone 后等待 Dialogue.dialogueUI.text 出现手机对话，按文本里的
   SEQUENCE2..7 文案解析位置、按 sequenceArray 取该位置弹种；读不到/超时则 value、pos 为空，
   由界面提示自行标记）；item（其余道具只更新阶段，不产出日志）；phase（player / dealer / item /
   idle / unknown，由庄家 AI 的 dealerHoldingShotgun / mainLoopFinished / dealerUsedItem 标志与
   道具阶段计时推断）。透视开关只影响 chamber / current 与 inverter 的 value。
4. 后台采样线程 MemorySource：按进程名找 PID → 只读打开并做 64 位/路径校验 →
   定位/扫描 ShellSpawner → 采样 → 去抖 → ShellTracker → 发布 ShellState 到内存
   （latest_state()），由 UI 线程按 poll_hz 取走。连接状态分三级（disconnected /
   waiting / connected）随 SourceStatus.phase 发布；定位/采样失败按指数退避重试，
   定位成功后每次采样都校验已读字段，连续失败达到阈值即判定定位失效并重新扫描，
   进程退出立即关闭句柄并发布 disconnected。不写文件、不起子进程；只有拿到稳定采样
   才发布新状态，游戏没运行/不在对局时不再刷新时间戳，UI 侧按 stale_seconds + 迟滞
   判定数据过期并回到未连接。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import struct
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

# =========================================================================== 1. Win32 只读进程内存
PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
TH32CS_SNAPPROCESS = 0x00000002
MEM_COMMIT = 0x1000
MEM_IMAGE = 0x1000000
PAGE_GUARD = 0x100
PAGE_NOACCESS = 0x01
READABLE_PROTECTS = frozenset({0x02, 0x04, 0x08, 0x20, 0x40, 0x80})
MAX_USER_ADDRESS = 0x7FFFFFFFFFFF

GAME_PROCESS_NAME = "Buckshot Roulette"


class ProcessMemoryError(RuntimeError):
    """无法打开或读取目标进程。"""


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


class MEMORY_BASIC_INFORMATION64(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_uint64),
        ("AllocationBase", ctypes.c_uint64),
        ("AllocationProtect", wt.DWORD),
        ("__alignment1", wt.DWORD),
        ("RegionSize", ctypes.c_uint64),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
        ("__alignment2", wt.DWORD),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel32.OpenProcess.restype = wt.HANDLE
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.CloseHandle.restype = wt.BOOL
_kernel32.VirtualQueryEx.argtypes = [
    wt.HANDLE,
    ctypes.c_void_p,
    ctypes.POINTER(MEMORY_BASIC_INFORMATION64),
    ctypes.c_size_t,
]
_kernel32.VirtualQueryEx.restype = ctypes.c_size_t
_kernel32.ReadProcessMemory.argtypes = [
    wt.HANDLE,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.POINTER(ctypes.c_size_t),
]
_kernel32.ReadProcessMemory.restype = wt.BOOL
_kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
_kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
_kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.Process32FirstW.restype = wt.BOOL
_kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.Process32NextW.restype = wt.BOOL
_kernel32.IsWow64Process.argtypes = [wt.HANDLE, ctypes.POINTER(wt.BOOL)]
_kernel32.IsWow64Process.restype = wt.BOOL
_kernel32.QueryFullProcessImageNameW.argtypes = [
    wt.HANDLE,
    wt.DWORD,
    wt.LPWSTR,
    ctypes.POINTER(wt.DWORD),
]
_kernel32.QueryFullProcessImageNameW.restype = wt.BOOL

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# 连接阶段（SourceStatus.phase / UI 状态栏 / 诊断共用）
CONNECTION_DISCONNECTED = "disconnected"
CONNECTION_WAITING = "waiting"
CONNECTION_CONNECTED = "connected"
CONNECTION_LABELS = {
    CONNECTION_DISCONNECTED: "未连接",
    CONNECTION_WAITING: "已连接（等待进入对局）",
    CONNECTION_CONNECTED: "已连接",
}


def connection_label(phase: str) -> str:
    return CONNECTION_LABELS.get(phase, CONNECTION_LABELS[CONNECTION_DISCONNECTED])


@dataclass(frozen=True)
class MemoryRegion:
    base: int
    size: int
    type: int

    @property
    def end(self) -> int:
        return self.base + self.size


def find_process_ids(name: str = GAME_PROCESS_NAME) -> list[int]:
    """按进程名（不含 .exe）精确查找所有匹配的 PID（Toolhelp32 快照顺序）。"""
    target = name.lower()
    if target.endswith(".exe"):
        target = target[:-4]
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE or not snapshot:
        return []
    pids: list[int] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            exe = entry.szExeFile.lower()
            stem = exe[:-4] if exe.endswith(".exe") else exe
            if stem == target:
                pids.append(int(entry.th32ProcessID))
            ok = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    return pids


try:
    _version_dll = ctypes.WinDLL("version", use_last_error=True)
    _version_dll.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.DWORD)]
    _version_dll.GetFileVersionInfoSizeW.restype = wt.DWORD
    _version_dll.GetFileVersionInfoW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        wt.DWORD,
        ctypes.c_void_p,
    ]
    _version_dll.GetFileVersionInfoW.restype = wt.BOOL
    _version_dll.VerQueryValueW.argtypes = [
        ctypes.c_void_p,
        wt.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wt.UINT),
    ]
    _version_dll.VerQueryValueW.restype = wt.BOOL
except (OSError, AttributeError):
    _version_dll = None


def read_exe_version(path: Optional[str]) -> Optional[str]:
    """尽力读 PE FileVersion（VS_FIXEDFILEINFO）；读不到或不合法返回 None。"""
    if not path or _version_dll is None:
        return None
    try:
        handle = wt.DWORD(0)
        size = _version_dll.GetFileVersionInfoSizeW(path, ctypes.byref(handle))
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not _version_dll.GetFileVersionInfoW(path, 0, size, buffer):
            return None
        pointer = ctypes.c_void_p()
        length = wt.UINT(0)
        if not _version_dll.VerQueryValueW(
            ctypes.cast(buffer, ctypes.c_void_p), "\\", ctypes.byref(pointer), ctypes.byref(length)
        ):
            return None
        if not pointer.value or length.value < 16:
            return None
        signature, _struc, ms, ls = struct.unpack("<IIII", ctypes.string_at(pointer.value, 16))
        if signature != 0xFEEF04BD:
            return None
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return None


@dataclass(frozen=True)
class ProcessInfo:
    """打开进程后尽力探测到的身份信息（路径/版本读不到时字段为 None）。"""

    pid: int
    image_path: Optional[str] = None
    version: Optional[str] = None
    is_wow64: bool = False
    path_matches_game: Optional[bool] = None

    @property
    def supported(self) -> bool:
        return not self.is_wow64 and self.path_matches_game is not False

    @property
    def reason(self) -> str:
        if self.is_wow64:
            return "目标进程是 32 位（WOW64），仅支持 64 位 Godot 4.1.1"
        if self.path_matches_game is False:
            return f"进程可执行文件不是 {GAME_PROCESS_NAME}.exe：{self.image_path}"
        return ""


def probe_process(proc, pid: int) -> ProcessInfo:
    """尽力探测 exe 路径/版本/位数；路径或版本读不到就跳过，不影响继续。"""
    image_path: Optional[str] = None
    try:
        getter = getattr(proc, "image_path", None)
        if callable(getter):
            image_path = getter()
    except Exception:
        image_path = None
    version = read_exe_version(image_path) if image_path else None
    matches: Optional[bool] = None
    if image_path:
        name = image_path.replace("/", "\\").rsplit("\\", 1)[-1].lower()
        stem = name[:-4] if name.endswith(".exe") else name
        matches = stem == GAME_PROCESS_NAME.lower()
    is_wow64 = bool(getattr(proc, "is_wow64", False))
    return ProcessInfo(pid, image_path, version, is_wow64, matches)


class ProcessMemory:
    """只读进程内存句柄。"""

    def __init__(self, pid: int):
        self.pid = int(pid)
        handle = _kernel32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, self.pid)
        if not handle:
            raise ProcessMemoryError(f"OpenProcess 失败（pid={self.pid}, err={ctypes.get_last_error()}）")
        self._handle = handle
        self._closed = False
        self._is_wow64 = False
        try:
            flag = wt.BOOL(False)
            if _kernel32.IsWow64Process(handle, ctypes.byref(flag)):
                self._is_wow64 = bool(flag.value)
        except Exception:
            self._is_wow64 = False

    @property
    def is_wow64(self) -> bool:
        return self._is_wow64

    def image_path(self) -> Optional[str]:
        """尽力读取进程可执行文件路径；失败返回 None（不视为错误）。"""
        if self._closed or not self._handle:
            return None
        size = wt.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        try:
            if _kernel32.QueryFullProcessImageNameW(self._handle, 0, buffer, ctypes.byref(size)):
                return buffer.value or None
        except Exception:
            pass
        return None

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            _kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> "ProcessMemory":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def read(self, address: int, size: int) -> Optional[bytes]:
        """读取失败或读取不完整时返回 None。"""
        if self._closed or address <= 0 or size < 0:
            return None
        if size == 0:
            return b""
        buffer = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        ok = _kernel32.ReadProcessMemory(
            self._handle, ctypes.c_void_p(address), buffer, size, ctypes.byref(got)
        )
        if not ok or got.value != size:
            return None
        return buffer.raw

    def read_u32(self, address: int) -> Optional[int]:
        raw = self.read(address, 4)
        return None if raw is None else struct.unpack("<I", raw)[0]

    def read_u64(self, address: int) -> Optional[int]:
        raw = self.read(address, 8)
        return None if raw is None else struct.unpack("<Q", raw)[0]

    def regions(self, include_image: bool = False) -> list[MemoryRegion]:
        """枚举可读的已提交内存区域。"""
        if self._closed:
            return []
        out: list[MemoryRegion] = []
        address = 0
        while address < MAX_USER_ADDRESS:
            mbi = MEMORY_BASIC_INFORMATION64()
            queried = _kernel32.VirtualQueryEx(
                self._handle, ctypes.c_void_p(address), ctypes.byref(mbi), ctypes.sizeof(mbi)
            )
            if not queried:
                break
            next_address = mbi.BaseAddress + mbi.RegionSize
            if mbi.State == MEM_COMMIT and not (mbi.Protect & PAGE_GUARD):
                protect = mbi.Protect & 0xFF
                readable = protect in READABLE_PROTECTS and protect != PAGE_NOACCESS
                if readable and (include_image or mbi.Type != MEM_IMAGE):
                    out.append(MemoryRegion(int(mbi.BaseAddress), int(mbi.RegionSize), int(mbi.Type)))
            if next_address <= address:
                break
            address = next_address
        return out


# =========================================================================== 2. Godot 4.1.1 内存布局
VARIANT_SIZE = 24
TYPE_NIL = 0
TYPE_BOOL = 1
TYPE_INT = 2
TYPE_FLOAT = 3
TYPE_STRING = 4
TYPE_OBJECT = 24
TYPE_ARRAY = 28

ARRAY_PRIVATE_REFCOUNT = 0
ARRAY_PRIVATE_VECTOR = 16
ARRAY_PRIVATE_READ_ONLY = 24
ARRAY_PRIVATE_TYPED_TYPE = 32

GDScriptInstance_OWNER = 0x10
GDScriptInstance_MEMBERS = 0x28
Object_SCRIPT_INSTANCE = 0x68

SHELLSPAWNER_DIALOGUE_INDEX = 0
DIALOGUE_UI_INDEX = 2
DIALOGUE_LOOPING_INDEX = 9
LABEL_TEXT_SCAN_BYTES = 2048
LABEL_TEXT_MAX_CHARS = 200
DIALOGUE_SCAN_INTERVAL_SECONDS = 0.25

SHELLSPAWNER_ROUND_MANAGER_INDEX = 2
SHELLSPAWNER_AI_INDEX = 12
SHELLSPAWNER_TEMP_INDEX = 15
SHELLSPAWNER_SEQ_INDEX = 16
SHELLSPAWNER_SEQ_ALIAS_INDEX = 21

ROUNDMANAGER_SHELLSPAWNER_INDEX = 15
ROUNDMANAGER_CURRENT_ROUND_INDEX = 17
ROUNDMANAGER_ITEMS_INDEX = 56

DEALER_HOLDING_SHOTGUN_INDEX = 31
DEALER_TARGET_INDEX = 32
DEALER_KNOWN_SHELL_INDEX = 33
DEALER_MAIN_LOOP_FINISHED_INDEX = 35
DEALER_USED_ITEM_INDEX = 37

ARRAY_TYPE_BYTES = struct.pack("<I", TYPE_ARRAY)

SCAN_CHUNK = 8 * 1024 * 1024
SMALL_REGION_LIMIT = 1024 * 1024
MEDIUM_REGION_LIMIT = 4 * 1024 * 1024


@dataclass(frozen=True)
class ShellSlot:
    """ShellSpawner 的 GDScriptInstance members 里定位到的槽位地址。"""

    members_base: int
    temp_slot: int
    seq_slot: int
    alias_slot: int


# --------------------------------------------------------------------------- 基础读取


def read_variant(proc: ProcessMemory, address: int) -> Optional[tuple[int, bytes]]:
    """返回 (type, 16 字节数据)；读失败返回 None。"""
    raw = proc.read(address, VARIANT_SIZE)
    if raw is None or len(raw) < VARIANT_SIZE:
        return None
    return struct.unpack_from("<I", raw, 0)[0], raw[8:24]


def decode_utf32(proc: ProcessMemory, pointer: int, max_chars: int = 24) -> Optional[str]:
    """读取 UTF-32LE 0 结尾字符串（Godot String 的 CowData 数据区）。"""
    if pointer == 0:
        return ""
    raw = proc.read(pointer, 4 * (max_chars + 1))
    if raw is None or len(raw) < 4:
        return None
    chars: list[str] = []
    for offset in range(0, len(raw) - 3, 4):
        code = struct.unpack_from("<I", raw, offset)[0]
        if code == 0:
            return "".join(chars)
        if code > 0x10FFFF:
            return None
        chars.append(chr(code))
        if len(chars) >= max_chars:
            return None
    return None


def read_string_array(
    proc: ProcessMemory,
    array_private: int,
    *,
    allowed_typed: tuple[int, ...] = (TYPE_STRING,),
    shell_only: bool = False,
    max_len: int = 16,
) -> Optional[list[str]]:
    """读取 Array[String] / Array 里的字符串元素。结构不合法返回 None。"""
    header = proc.read(array_private, 40)
    if header is None or len(header) < 40:
        return None
    refcount = struct.unpack_from("<I", header, ARRAY_PRIVATE_REFCOUNT)[0]
    vector = struct.unpack_from("<Q", header, ARRAY_PRIVATE_VECTOR)[0]
    read_only = struct.unpack_from("<Q", header, ARRAY_PRIVATE_READ_ONLY)[0]
    typed_type = struct.unpack_from("<I", header, ARRAY_PRIVATE_TYPED_TYPE)[0]
    if not (1 <= refcount <= 64) or read_only != 0:
        return None
    if typed_type not in allowed_typed:
        return None
    if vector == 0:
        return []
    size_raw = proc.read(vector - 4, 4)
    if size_raw is None:
        return None
    size = struct.unpack("<I", size_raw)[0]
    if size > max_len:
        return None
    if size == 0:
        return []
    raw = proc.read(vector, size * VARIANT_SIZE)
    if raw is None or len(raw) < size * VARIANT_SIZE:
        return None
    out: list[str] = []
    cache: dict[int, str] = {}
    for index in range(size):
        offset = index * VARIANT_SIZE
        vtype = struct.unpack_from("<I", raw, offset)[0]
        if vtype != TYPE_STRING:
            return None
        string_ptr = struct.unpack_from("<Q", raw, offset + 8)[0]
        text = cache.get(string_ptr)
        if text is None:
            text = decode_utf32(proc, string_ptr, 24)
            if text is None:
                return None
            cache[string_ptr] = text
        if shell_only and text not in SHELL_KINDS:
            return None
        out.append(text)
    return out


def read_bool_member(proc: ProcessMemory, slot: int) -> Optional[bool]:
    variant = read_variant(proc, slot)
    if variant is None or variant[0] != TYPE_BOOL:
        return None
    return bool(variant[1][0])


def read_string_member(proc: ProcessMemory, slot: int) -> Optional[str]:
    variant = read_variant(proc, slot)
    if variant is None or variant[0] != TYPE_STRING:
        return None
    pointer = struct.unpack_from("<Q", variant[1], 0)[0]
    return decode_utf32(proc, pointer, 32)


def read_object_member(proc: ProcessMemory, slot: int) -> Optional[tuple[int, int]]:
    variant = read_variant(proc, slot)
    if variant is None or variant[0] != TYPE_OBJECT:
        return None
    object_id, obj = struct.unpack_from("<QQ", variant[1], 0)
    if obj == 0:
        return None
    return object_id, obj


def resolve_script_members(
    proc: ProcessMemory, obj_ptr: int, validator: Callable[[int], bool]
) -> Optional[int]:
    """从 Object* 找到它的 GDScriptInstance 并返回 members Vector 数据指针。

    优先用已知偏移 Object+0x68；失败时扫描 Object 头部找 owner==obj 的 GDScriptInstance。
    """
    candidates: list[int] = []
    direct = proc.read_u64(obj_ptr + Object_SCRIPT_INSTANCE)
    if direct:
        candidates.append(direct)
    raw = proc.read(obj_ptr, 0x800)
    if raw:
        for offset in range(0, len(raw) - 8, 8):
            pointer = struct.unpack_from("<Q", raw, offset)[0]
            if 0x10000 <= pointer <= 0x7FFFFFFFFFFF and pointer not in candidates:
                candidates.append(pointer)
    for script_instance in candidates:
        head = proc.read(script_instance, 0x30)
        if head is None or len(head) < 0x30:
            continue
        owner = struct.unpack_from("<Q", head, GDScriptInstance_OWNER)[0]
        if owner != obj_ptr:
            continue
        members = struct.unpack_from("<Q", head, GDScriptInstance_MEMBERS)[0]
        if not members:
            continue
        if validator(members):
            return members
    return None


# --------------------------------------------------------------------------- 定位 ShellSpawner


def _validate_shell_slot_at(proc: ProcessMemory, temp_slot: int) -> Optional[ShellSlot]:
    seq_slot = temp_slot + VARIANT_SIZE
    alias_slot = seq_slot + (SHELLSPAWNER_SEQ_ALIAS_INDEX - SHELLSPAWNER_SEQ_INDEX) * VARIANT_SIZE

    v_temp = read_variant(proc, temp_slot)
    if v_temp is None or v_temp[0] != TYPE_ARRAY:
        return None
    v_seq = read_variant(proc, seq_slot)
    if v_seq is None or v_seq[0] != TYPE_ARRAY:
        return None
    v_alias = read_variant(proc, alias_slot)
    if v_alias is None or v_alias[0] != TYPE_ARRAY:
        return None

    ap_temp = struct.unpack_from("<Q", v_temp[1], 0)[0]
    ap_seq = struct.unpack_from("<Q", v_seq[1], 0)[0]
    ap_alias = struct.unpack_from("<Q", v_alias[1], 0)[0]
    if not ap_temp or not ap_seq or ap_alias != ap_seq or ap_temp == ap_seq:
        return None

    # 邻域结构校验：index 14 = locationIndex(int)，13 = spawnedShell(Object)，12 = ai(Object)
    v_loc = read_variant(proc, temp_slot - VARIANT_SIZE)
    if v_loc is None or v_loc[0] != TYPE_INT:
        return None
    v_shell = read_variant(proc, temp_slot - 2 * VARIANT_SIZE)
    if v_shell is None or v_shell[0] != TYPE_OBJECT:
        return None
    v_ai = read_variant(proc, temp_slot - 3 * VARIANT_SIZE)
    if v_ai is None or v_ai[0] != TYPE_OBJECT:
        return None

    temp_values = read_string_array(
        proc, ap_temp, allowed_typed=(TYPE_STRING,), shell_only=True, max_len=16
    )
    if temp_values is None:
        return None
    seq_values = read_string_array(
        proc, ap_seq, allowed_typed=(TYPE_STRING,), shell_only=True, max_len=16
    )
    if seq_values is None or len(seq_values) > len(temp_values):
        return None

    return ShellSlot(
        members_base=temp_slot - SHELLSPAWNER_TEMP_INDEX * VARIANT_SIZE,
        temp_slot=temp_slot,
        seq_slot=seq_slot,
        alias_slot=alias_slot,
    )


def _scan_region_for_slot(proc: ProcessMemory, region) -> Optional[ShellSlot]:
    needle = ARRAY_TYPE_BYTES
    offset = 0
    while offset < region.size:
        chunk_len = min(SCAN_CHUNK, region.size - offset)
        read_len = min(chunk_len + len(needle) - 1, region.size - offset)
        data = proc.read(region.base + offset, read_len)
        if data is None:
            # 区域里偶有读不了的页：缩小块重试，实在不行跳过
            while data is None and chunk_len > 0x10000:
                chunk_len //= 2
                read_len = min(chunk_len + len(needle) - 1, region.size - offset)
                data = proc.read(region.base + offset, read_len)
            if data is None:
                offset += chunk_len
                continue
        limit = min(chunk_len, len(data))
        position = 0
        while True:
            found = data.find(needle, position)
            if found < 0 or found >= limit:
                break
            position = found + 1
            # 快速过滤：temp 后第 1 个、第 6 个槽位也必须是 ARRAY 类型
            if found + VARIANT_SIZE + 4 <= len(data) and data[found + VARIANT_SIZE : found + VARIANT_SIZE + 4] != needle:
                continue
            alias_offset = found + (SHELLSPAWNER_SEQ_ALIAS_INDEX - SHELLSPAWNER_TEMP_INDEX) * VARIANT_SIZE
            if alias_offset + 4 <= len(data) and data[alias_offset : alias_offset + 4] != needle:
                continue
            slot = _validate_shell_slot_at(proc, region.base + offset + found)
            if slot is not None:
                return slot
        offset += chunk_len
    return None


def find_shell_slot(proc: ProcessMemory) -> Optional[ShellSlot]:
    """扫描进程内存定位 ShellSpawner 的 sequenceArray 成员槽位。

    分档扫描（小区域优先）以便在游戏进行中快速命中；找不到再扫大区域。
    """
    regions = [r for r in proc.regions(include_image=False) if r.size > 0]
    tiers = (
        sorted((r for r in regions if r.size <= SMALL_REGION_LIMIT), key=lambda r: r.size),
        sorted((r for r in regions if SMALL_REGION_LIMIT < r.size <= MEDIUM_REGION_LIMIT), key=lambda r: r.size),
        sorted((r for r in regions if r.size > MEDIUM_REGION_LIMIT), key=lambda r: r.size),
    )
    for tier in tiers:
        for region in tier:
            slot = _scan_region_for_slot(proc, region)
            if slot is not None:
                return slot
    return None


# --------------------------------------------------------------------------- 采样


class GameMemory:
    """缓存定位结果，按固定槽位读取实时弹序与相关状态。"""

    MAX_CONSECUTIVE_FAILURES = 5

    def __init__(self, proc: ProcessMemory):
        self.proc = proc
        self.slot: Optional[ShellSlot] = None
        self.round_manager_members: Optional[int] = None
        self.dealer_ai_members: Optional[int] = None
        self.dialogue_members: Optional[int] = None
        self.dialogue_text_offset: Optional[int] = None
        self._dialogue_scan_after = 0.0
        self._failures = 0
        self._last_good: Optional[RawSample] = None

    def reset(self) -> None:
        self.slot = None
        self.round_manager_members = None
        self.dealer_ai_members = None
        self.dialogue_members = None
        self.dialogue_text_offset = None
        self._dialogue_scan_after = 0.0
        self._failures = 0

    def locate(self) -> bool:
        self.reset()
        self.slot = find_shell_slot(self.proc)
        return self.slot is not None

    def sample(self) -> Optional[RawSample]:
        """按已定位的槽位采样；尚未定位（slot is None）时返回 None，由调用方决定何时 locate()。"""
        if self.slot is None:
            return None
        sample = self._sample_at_slot()
        if sample is None:
            self._failures += 1
            if self._failures >= self.MAX_CONSECUTIVE_FAILURES:
                self.reset()
                return None
            return self._last_good
        self._failures = 0
        self._last_good = sample
        return sample

    # ------------------------------------------------------------------ 内部

    def _sample_at_slot(self) -> Optional[RawSample]:
        slot = self.slot
        if slot is None:
            return None
        variant = read_variant(self.proc, slot.seq_slot)
        if variant is None or variant[0] != TYPE_ARRAY:
            return None
        array_private = struct.unpack_from("<Q", variant[1], 0)[0]
        if not array_private:
            return None
        chamber = read_string_array(
            self.proc, array_private, allowed_typed=(TYPE_STRING,), shell_only=True, max_len=16
        )
        if chamber is None:
            return None

        initial = self._read_initial(slot)
        current_round = None
        items = None
        dealer_holding = None
        main_loop_finished = None
        dealer_used_item = None
        dealer_target = None
        known_shell = None
        dialogue_text = None
        dialogue_looping = None

        rm_members = self._round_manager_members(slot)
        if rm_members is not None:
            current_round = self._read_current_round(rm_members)
            items = self._read_player_items(rm_members)
        ai_members = self._dealer_ai_members(slot)
        if ai_members is not None:
            dealer_holding = read_bool_member(self.proc, ai_members + DEALER_HOLDING_SHOTGUN_INDEX * VARIANT_SIZE)
            main_loop_finished = read_bool_member(
                self.proc, ai_members + DEALER_MAIN_LOOP_FINISHED_INDEX * VARIANT_SIZE
            )
            dealer_used_item = read_bool_member(self.proc, ai_members + DEALER_USED_ITEM_INDEX * VARIANT_SIZE)
            dealer_target = read_string_member(self.proc, ai_members + DEALER_TARGET_INDEX * VARIANT_SIZE)
            known_shell = read_string_member(self.proc, ai_members + DEALER_KNOWN_SHELL_INDEX * VARIANT_SIZE)
        dialogue_text, dialogue_looping = self._read_dialogue(slot)

        return RawSample(
            ap=array_private,
            chamber=tuple(chamber),
            initial=initial,
            current_round=current_round,
            items=items,
            dealer_holding=dealer_holding,
            main_loop_finished=main_loop_finished,
            dealer_used_item=dealer_used_item,
            dealer_target=dealer_target,
            known_shell=known_shell,
            dialogue_text=dialogue_text,
            dialogue_looping=dialogue_looping,
        )

    def _read_initial(self, slot: ShellSlot) -> Optional[tuple[int, int]]:
        variant = read_variant(self.proc, slot.temp_slot)
        if variant is None or variant[0] != TYPE_ARRAY:
            return None
        array_private = struct.unpack_from("<Q", variant[1], 0)[0]
        if not array_private:
            return None
        temp = read_string_array(
            self.proc, array_private, allowed_typed=(TYPE_STRING,), shell_only=True, max_len=16
        )
        if temp is None:
            return None
        live = temp.count("live")
        blank = temp.count("blank")
        if live + blank != len(temp):
            return None
        return live, blank

    def _read_current_round(self, rm_members: int) -> Optional[int]:
        variant = read_variant(self.proc, rm_members + ROUNDMANAGER_CURRENT_ROUND_INDEX * VARIANT_SIZE)
        if variant is None or variant[0] != TYPE_INT:
            return None
        value = struct.unpack_from("<q", variant[1], 0)[0]
        return int(value) if value > 0 else None

    def _validate_rm_members(self, members: int) -> bool:
        variant = read_variant(self.proc, members + ROUNDMANAGER_CURRENT_ROUND_INDEX * VARIANT_SIZE)
        if variant is None or variant[0] != TYPE_INT:
            return False
        shell_spawner = read_variant(self.proc, members + ROUNDMANAGER_SHELLSPAWNER_INDEX * VARIANT_SIZE)
        return shell_spawner is not None and shell_spawner[0] == TYPE_OBJECT

    def _round_manager_members(self, slot: ShellSlot) -> Optional[int]:
        obj = read_object_member(self.proc, slot.members_base + SHELLSPAWNER_ROUND_MANAGER_INDEX * VARIANT_SIZE)
        if obj is None:
            self.round_manager_members = None
            return None
        _, obj_ptr = obj
        cached = self.round_manager_members
        if cached is not None and self._validate_rm_members(cached):
            return cached
        self.round_manager_members = resolve_script_members(self.proc, obj_ptr, self._validate_rm_members)
        return self.round_manager_members

    def _validate_ai_members(self, members: int) -> bool:
        for index in (
            DEALER_HOLDING_SHOTGUN_INDEX,
            DEALER_MAIN_LOOP_FINISHED_INDEX,
            DEALER_USED_ITEM_INDEX,
        ):
            variant = read_variant(self.proc, members + index * VARIANT_SIZE)
            if variant is None or variant[0] != TYPE_BOOL:
                return False
        for index in (DEALER_TARGET_INDEX, DEALER_KNOWN_SHELL_INDEX):
            variant = read_variant(self.proc, members + index * VARIANT_SIZE)
            if variant is None or variant[0] != TYPE_STRING:
                return False
        return True

    def _dealer_ai_members(self, slot: ShellSlot) -> Optional[int]:
        obj = read_object_member(self.proc, slot.members_base + SHELLSPAWNER_AI_INDEX * VARIANT_SIZE)
        if obj is None:
            self.dealer_ai_members = None
            return None
        _, obj_ptr = obj
        cached = self.dealer_ai_members
        if cached is not None and self._validate_ai_members(cached):
            return cached
        self.dealer_ai_members = resolve_script_members(self.proc, obj_ptr, self._validate_ai_members)
        return self.dealer_ai_members

    def _validate_dialogue_members(self, members: int) -> bool:
        for index in (0, 2, 3):
            variant = read_variant(self.proc, members + index * VARIANT_SIZE)
            if variant is None or variant[0] != TYPE_OBJECT:
                return False
        variant = read_variant(self.proc, members + 1 * VARIANT_SIZE)
        if variant is None or variant[0] != TYPE_ARRAY:
            return False
        for index in (4, 5):
            variant = read_variant(self.proc, members + index * VARIANT_SIZE)
            if variant is None or variant[0] not in (TYPE_FLOAT, TYPE_INT):
                return False
        return True

    def _dialogue_members(self, slot: ShellSlot) -> Optional[int]:
        obj = read_object_member(
            self.proc, slot.members_base + SHELLSPAWNER_DIALOGUE_INDEX * VARIANT_SIZE
        )
        if obj is None:
            self.dialogue_members = None
            return None
        _, obj_ptr = obj
        cached = self.dialogue_members
        if cached is not None and self._validate_dialogue_members(cached):
            return cached
        self.dialogue_members = resolve_script_members(
            self.proc, obj_ptr, self._validate_dialogue_members
        )
        return self.dialogue_members

    @staticmethod
    def _plausible_dialogue_text(text: Optional[str]) -> bool:
        if not text or len(text) > LABEL_TEXT_MAX_CHARS:
            return False
        for char in text:
            code = ord(char)
            if code == 0x7F or (code < 0x20 and char not in "\n\t"):
                return False
        return any(char.isalnum() or ord(char) > 0x7F for char in text)

    def _discover_label_text_offset(self, label_obj: int) -> tuple[Optional[int], Optional[str]]:
        """在 Label 对象内扫描 String 指针，找到对话文本字段并返回 (偏移, 文本)。"""
        for limit in (LABEL_TEXT_SCAN_BYTES, LABEL_TEXT_SCAN_BYTES // 2, LABEL_TEXT_SCAN_BYTES // 4):
            raw = self.proc.read(label_obj, limit)
            if raw is None:
                continue
            best: tuple[int, str] | None = None
            best_score = -1
            seen: set[int] = set()
            for offset in range(0, len(raw) - 7, 8):
                pointer = struct.unpack_from("<Q", raw, offset)[0]
                if pointer < 0x10000 or pointer > MAX_USER_ADDRESS or pointer in seen:
                    continue
                seen.add(pointer)
                text = decode_utf32(self.proc, pointer, LABEL_TEXT_MAX_CHARS)
                if not self._plausible_dialogue_text(text):
                    continue
                assert text is not None
                score = len(text) + (50 if "\n" in text else 0)
                if score > best_score:
                    best_score = score
                    best = (offset, text)
            if best is not None:
                return best
        return None, None

    def _read_label_text(self, label_obj: int) -> Optional[str]:
        offset = self.dialogue_text_offset
        if offset is not None:
            pointer = self.proc.read_u64(label_obj + offset)
            if pointer is None:
                self.dialogue_text_offset = None
            elif pointer == 0:
                return None
            else:
                text = decode_utf32(self.proc, pointer, LABEL_TEXT_MAX_CHARS)
                if text is not None and not text:
                    return None  # 字段正确，只是文本暂时为空；保留已发现的偏移
                if self._plausible_dialogue_text(text):
                    return text
                self.dialogue_text_offset = None
        now = time.monotonic()
        if now < self._dialogue_scan_after:
            return None
        offset, text = self._discover_label_text_offset(label_obj)
        if offset is None:
            self._dialogue_scan_after = now + DIALOGUE_SCAN_INTERVAL_SECONDS
            return None
        self.dialogue_text_offset = offset
        return text

    def _read_dialogue(self, slot: ShellSlot) -> tuple[Optional[str], Optional[bool]]:
        members = self._dialogue_members(slot)
        if members is None:
            return None, None
        label = read_object_member(self.proc, members + DIALOGUE_UI_INDEX * VARIANT_SIZE)
        if label is None:
            return None, None
        _, label_obj = label
        text = self._read_label_text(label_obj)
        loop_variant = read_variant(self.proc, members + DIALOGUE_LOOPING_INDEX * VARIANT_SIZE)
        looping = None
        if loop_variant is not None and loop_variant[0] == TYPE_BOOL:
            looping = bool(loop_variant[1][0])
        return text, looping

    def _read_player_items(self, rm_members: int) -> Optional[tuple[str, ...]]:
        variant = read_variant(self.proc, rm_members + ROUNDMANAGER_ITEMS_INDEX * VARIANT_SIZE)
        if variant is None or variant[0] != TYPE_ARRAY:
            return None
        array_private = struct.unpack_from("<Q", variant[1], 0)[0]
        if not array_private:
            return None
        values = read_string_array(
            self.proc,
            array_private,
            allowed_typed=(TYPE_NIL, TYPE_STRING),
            shell_only=False,
            max_len=32,
        )
        if values is None:
            return None
        return tuple(values)


# =========================================================================== 3. 状态模型与采样状态机
LIVE = "live"
BLANK = "blank"
SHELL_KINDS = (LIVE, BLANK)
DEFAULT_STALE_SECONDS = 3.0

ITEM_PHASE_SECONDS = {
    "beer": 5.8,
    "inverter": 3.2,
    "magnifying glass": 2.5,
    "burner phone": 7.9,
    "handcuffs": 4.2,
    "cigarettes": 5.0,
    "handsaw": 4.5,
    "expired medicine": 3.0,
    "adrenaline": 5.5,
}
GENERIC_ITEM_SECONDS = 2.0
BEER_PENDING_SECONDS = 8.0
PHONE_RESULT_TIMEOUT_SECONDS = 9.0

# BurnerPhone.SendDialogue 在游戏内对话里显示：
#   tr("SEQUENCE2".."SEQUENCE7") + "\n" + "... " + tr("LIVEROUND"/"BLANKROUND")
# 各语言的前缀取自游戏 v2.2.0.6 PCK 的 Sheet26 / Sheet47 翻译（兼容两套文案，去掉尾部空白与省略号）。
# 前缀只负责定位序号（2..7）；弹种直接读 sequenceArray 对应位置，不依赖翻译后缀。
_PHONE_PREFIX_FAMILIES = {
    2: (
        "DEUXIÈME CARTOUCHE", "DRUGI NABÓJ", "SECOND SHELL", "SECONDO PROIETTILE",
        "SEGUNDO CARTUCHO", "TEINE PADRUN", "ZWEITE PATRONE", "İKİNCİ FİŞEK", "ВТОРОЙ ПАТРОН",
        "ДРУГИЙ ПАТРОН", "二つ目の薬包", "二発目", "第二发子弹", "第二發子彈", "두 번째 탄",
    ),
    3: (
        "DRITTE PATRONE", "KOLMAS PADRUN", "TERCEIRO CARTUCHO", "TERCER CARTUCHO",
        "TERZO PROIETTILE", "THIRD SHELL", "TROISIÈME CARTOUCHE", "TRZECI NABÓJ", "ÜÇÜNCÜ FİŞEK",
        "ТРЕТІЙ ПАТРОН", "ТРЕТИЙ ПАТРОН", "三つ目の薬包", "三発目", "第三发子弹", "第三發子彈", "세 번째 탄",
    ),
    4: (
        "CUARTO CARTUCHO", "CZWARTY NABÓJ", "DÖRDÜNCÜ FİŞEK", "FOURTH SHELL", "NELJAS PADRUN",
        "QUARTO CARTUCHO", "QUARTO PROIETTILE", "QUATRIÈME CARTOUCHE", "VIERTE PATRONE",
        "ЧЕТВЕРТИЙ ПАТРОН", "ЧЕТВЕРТЫЙ ПАТРОН", "四つ目の薬包", "四発目", "第四发子弹", "第四發子彈", "네 번째 탄",
    ),
    5: (
        "BEŞİNCİ FİŞEK", "CINQUIÈME CARTOUCHE", "FIFTH SHELL", "FÜNFTE PATRONE", "PIĄTY NABÓJ",
        "QUINTO CARTUCHO", "QUINTO PROIETTILE", "VIIES PADRUN", "П'ЯТИЙ ПАТРОН", "ПЯТЫЙ ПАТРОН",
        "五つ目の薬包", "五発目", "第五发子弹", "第五發子彈", "다섯 번째 탄",
    ),
    6: (
        "ALTINCI FİŞEK", "KUUES PADRUN", "SECHSTE PATRONE", "SESTO PROIETTILE", "SEXTO CARTUCHO",
        "SIXIÈME CARTOUCHE", "SIXTH SHELL", "SZÓSTY NABÓJ", "ШЕСТОЙ ПАТРОН", "ШОСТИЙ ПАТРОН",
        "六つ目の薬包", "六発目", "第六发子弹", "第六發子彈", "여섯 번째 탄",
    ),
    7: (
        "SEITSMES PADRUN", "SEPTIÈME CARTOUCHE", "SETTIMO PROIETTILE", "SEVENTH SHELL",
        "SIEBTE PATRONE", "SIÓDMY NABÓJ", "SÉPTIMO CARTUCHO", "SÉTIMO CARTUCHO", "YEDİNCİ FİŞEK",
        "СЕДЬМОЙ ПАТРОН", "СЬОМИЙ ПАТРОН", "七つ目の薬包", "七発目", "第七发子弹", "第七發子彈", "일곱 번째 탄",
    ),
}


def _normalize_phone_prefix(text: str) -> str:
    """统一手机对话首行：去首尾空白与末尾的空白/句点/省略号。"""
    text = text.strip()
    while text and text[-1] in " .…。·":
        text = text[:-1].rstrip()
    return text


PHONE_PREFIX_POSITIONS = {
    _normalize_phone_prefix(prefix): pos
    for pos, prefixes in _PHONE_PREFIX_FAMILIES.items()
    for prefix in prefixes
}


def phone_reveal_position(text: Optional[str]) -> Optional[int]:
    """从手机对话文本首行解析揭示的位置（2..7）；不是手机揭晓文本返回 None。"""
    if not text:
        return None
    first_line = text.split("\n", 1)[0]
    return PHONE_PREFIX_POSITIONS.get(_normalize_phone_prefix(first_line))


@dataclass(frozen=True)
class RawSample:
    """一次内存采样。字段为 None 表示该信息本次不可用（不影响 chamber 主数据）。"""

    ap: int
    chamber: tuple[str, ...]
    initial: tuple[int, int] | None = None
    current_round: int | None = None
    items: tuple[str, ...] | None = None
    dealer_holding: bool | None = None
    main_loop_finished: bool | None = None
    dealer_used_item: bool | None = None
    dealer_target: str | None = None
    known_shell: str | None = None
    dialogue_text: str | None = None
    dialogue_looping: bool | None = None


@dataclass(frozen=True)
class Counts:
    """实弹 / 空包弹数量。"""

    live: int = 0
    blank: int = 0

    @property
    def total(self) -> int:
        return self.live + self.blank


@dataclass(frozen=True)
class StateEvent:
    id: int
    type: str
    value: Optional[str] = None
    pos: Optional[int] = None


@dataclass(frozen=True)
class ShellState:
    """采样线程发布、UI 线程消费的内存状态（时间戳用于判断新鲜度）。"""

    ts: float = 0.0
    seq: int = 0
    in_game: bool = False
    round_id: int = 0
    initial: Counts = Counts()
    remaining: Counts = Counts()
    chamber: tuple[Optional[str], ...] = ()
    current: Optional[str] = None
    phase: str = "unknown"
    event: Optional[StateEvent] = None

    def is_fresh(self, now: float, max_age: float = DEFAULT_STALE_SECONDS) -> bool:
        """ts 距今超过 max_age 秒视为过期；ts 缺失/非法一律视为过期。"""
        if self.ts <= 0:
            return False
        return (now - self.ts) <= max_age


class SampleDebouncer:
    """连续两次读到相同样本才认为稳定，过滤游戏线程改数组瞬间的半成品数据。"""

    def __init__(self) -> None:
        self._stable: Optional[RawSample] = None
        self._pending: Optional[RawSample] = None

    def reset(self) -> None:
        self._stable = None
        self._pending = None

    def update(self, sample: Optional[RawSample]) -> Optional[RawSample]:
        if sample is None:
            self._stable = None
            self._pending = None
            return None
        if self._stable is not None and sample == self._stable:
            return self._stable
        if self._pending is not None and sample == self._pending:
            self._stable = sample
            self._pending = None
            return sample
        self._pending = sample
        return self._stable


class ShellTracker:
    """根据稳定采样维护 round_id / initial / event / phase 并生成 ShellState。

    attach 快照：首次更新（或重定位/重连后）直接从当前内存推断出完整状态：
    remaining = sequenceArray 计数、initial = tempSequence 计数、round_id = RoundManager.currentRound
    （读不到时退回递增计数）、chamber/current 由 sequenceArray 给出（透视开关控制是否展示）。
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """清空回合状态（进程退出/重连/重新定位后调用，避免旧进程状态污染 attach 快照）。"""
        self.round_id = 0
        self.initial_live = 0
        self.initial_blank = 0
        self.event_id = 0
        self.event: Optional[StateEvent] = None
        self.phase = "idle"
        self.seq = 0
        self._prev_ap = 0
        self._prev_chamber: tuple[str, ...] = ()
        self._prev_in_game = False
        self._seen_items: set[str] = set()
        self._items_synced = False
        self._item_phase_until = 0.0
        self._pending_beer_until = 0.0
        self._phone_pending_until = 0.0
        self._phone_baseline: Optional[str] = None
        self._raw_round: Optional[int] = None

    # ------------------------------------------------------------------ 更新

    def update(self, sample: Optional[RawSample], now: float, esp_on: bool) -> ShellState:
        if sample is None:
            sample = RawSample(ap=0, chamber=())
        chamber = sample.chamber
        raw_round = sample.current_round if sample.current_round and sample.current_round > 0 else None
        if chamber:
            raw_round_changed = (
                raw_round is not None and self._raw_round is not None and raw_round != self._raw_round
            )
            if (
                not self._prev_in_game
                or sample.ap != self._prev_ap
                or len(chamber) > len(self._prev_chamber)
                or raw_round_changed
            ):
                self._start_round(sample, raw_round)
            else:
                if raw_round is not None and self._raw_round is None:
                    # 首次读到 currentRound：补正 round_id（不改 initial/事件）
                    self.round_id = raw_round
                if len(chamber) == len(self._prev_chamber) - 1 and chamber == self._prev_chamber[1:]:
                    self._handle_removal(sample, now)
                elif len(chamber) == len(self._prev_chamber) and chamber != self._prev_chamber:
                    if chamber[0] != self._prev_chamber[0] and chamber[1:] == self._prev_chamber[1:]:
                        self._emit("inverter", chamber[0] if esp_on else None, None)
            if raw_round is not None:
                self._raw_round = raw_round
            self._handle_items(sample, now)
            self._poll_phone(sample, now)
            self.phase = self._compute_phase(sample, now)
            self._prev_chamber = chamber
            self._prev_ap = sample.ap
            self._prev_in_game = True
        else:
            self._prev_in_game = False
            self._prev_chamber = ()
            self._prev_ap = sample.ap
            self.phase = "idle"
            self._pending_beer_until = 0.0
            self._item_phase_until = 0.0
            self._phone_pending_until = 0.0
            self._phone_baseline = None
            self._seen_items.clear()
            self._items_synced = False
        return self._build_state(chamber, now, esp_on)

    # ------------------------------------------------------------------ 内部

    def _emit(self, event_type: str, value: Optional[str] = None, pos: Optional[int] = None) -> None:
        self.event_id += 1
        self.event = StateEvent(self.event_id, event_type, value, pos)

    def _initial_counts(self, sample: RawSample) -> tuple[int, int]:
        live = sample.chamber.count(LIVE)
        blank = len(sample.chamber) - live
        if sample.initial is not None:
            init_live, init_blank = sample.initial
            if init_live >= live and init_blank >= blank and init_live + init_blank > 0:
                return init_live, init_blank
        return live, blank

    def _start_round(self, sample: RawSample, raw_round: Optional[int] = None) -> None:
        if raw_round is not None:
            self.round_id = int(raw_round)
        else:
            self.round_id += 1
        self.initial_live, self.initial_blank = self._initial_counts(sample)
        self._seen_items = set()
        self._items_synced = False
        self._item_phase_until = 0.0
        self._pending_beer_until = 0.0
        self._phone_pending_until = 0.0
        self._phone_baseline = None
        self._emit("round_start")

    def _handle_removal(self, sample: RawSample, now: float) -> None:
        removed = self._prev_chamber[0]
        dealer_item_phase = (
            sample.dealer_holding is False
            and sample.main_loop_finished is False
            and sample.dealer_used_item is True
        )
        if now < self._pending_beer_until or dealer_item_phase:
            event_type = "beer"
        else:
            event_type = "shot"
        self._pending_beer_until = 0.0
        self._emit(event_type, removed)

    def _handle_items(self, sample: RawSample, now: float) -> None:
        items = sample.items
        if items is None:
            return
        if not self._items_synced:
            self._seen_items = set(items)
            self._items_synced = True
            return
        if not items:
            self._seen_items.clear()
            return
        current = set(items)
        if not current.issuperset(self._seen_items):
            # 回合内数组被清空/重置（BeginPlayerTurn 等）：只重新同步，不误报事件
            self._seen_items = current
            return
        for item in items:
            if item in self._seen_items:
                continue
            self._seen_items.add(item)
            self._on_item_used(item, sample, now)

    def _on_item_used(self, item: str, sample: RawSample, now: float) -> None:
        self._item_phase_until = now + ITEM_PHASE_SECONDS.get(item, GENERIC_ITEM_SECONDS)
        if item == "beer":
            self._pending_beer_until = now + BEER_PENDING_SECONDS
            return
        if item == "inverter":
            return  # 由 chamber[0] 翻转检测触发 inverter 事件
        if item == "magnifying glass":
            value = sample.chamber[0] if sample.chamber else None
            self._emit("magnifier", value)
            return
        if item == "burner phone":
            # 手机位置/弹种写在 Dialogue.dialogueUI.text：开启窗口等待对话文本出现
            if len(sample.chamber) <= 1:
                self._emit("phone")
            else:
                self._phone_pending_until = now + PHONE_RESULT_TIMEOUT_SECONDS
                self._phone_baseline = sample.dialogue_text
            return
        self._emit("item")

    def _poll_phone(self, sample: RawSample, now: float) -> None:
        """手机使用后等待对话文本变成揭晓文案，解析位置并按 sequenceArray 取弹种。

        只认文本变化或正在逐字显示（Dialogue.looping）的文案，避免把上一次手机留下
        的旧文本当成这次的揭晓；超时读不到则发出 value/pos 为空的事件（日志提示自行标记）。
        """
        if self._phone_pending_until <= 0.0:
            return
        if now > self._phone_pending_until:
            self._phone_pending_until = 0.0
            self._phone_baseline = None
            self._emit("phone")
            return
        text = sample.dialogue_text
        pos = phone_reveal_position(text)
        if pos is None or pos > len(sample.chamber):
            return
        baseline = self._phone_baseline
        fresh = (sample.dialogue_looping is True) if baseline is None else (
            text != baseline or sample.dialogue_looping is True
        )
        if not fresh:
            return
        kind = sample.chamber[pos - 1]
        if kind not in SHELL_KINDS:
            return
        self._phone_pending_until = 0.0
        self._phone_baseline = None
        self._emit("phone", kind, pos)

    def _compute_phase(self, sample: RawSample, now: float) -> str:
        if not sample.chamber:
            return "idle"
        if sample.dealer_holding is True:
            return "dealer"
        if sample.main_loop_finished is False and sample.dealer_used_item is True:
            return "item"
        if now < self._item_phase_until:
            return "item"
        if (
            sample.dealer_holding is None
            or sample.main_loop_finished is None
            or sample.dealer_used_item is None
        ):
            return "unknown"
        return "player"

    def _build_state(self, chamber: tuple[str, ...], now: float, esp_on: bool) -> ShellState:
        self.seq += 1
        in_game = bool(chamber)
        if in_game:
            live = chamber.count(LIVE)
            blank = len(chamber) - live
            chamber_field: tuple[Optional[str], ...] = tuple(chamber) if esp_on else ()
            current: Optional[str] = chamber[0] if esp_on else None
        else:
            live = 0
            blank = 0
            chamber_field = ()
            current = None
        return ShellState(
            ts=now,
            seq=self.seq,
            in_game=in_game,
            round_id=self.round_id,
            initial=Counts(self.initial_live, self.initial_blank),
            remaining=Counts(live, blank),
            chamber=chamber_field,
            current=current,
            phase=self.phase,
            event=self.event,
        )


# =========================================================================== 4. 后台采样线程
DEFAULT_SAMPLE_HZ = 50
DEFAULT_RESCAN_SECONDS = 1.5
DEFAULT_MAX_RESCAN_SECONDS = 6.0
NO_PROCESS_WAIT_SECONDS = 0.5
DEFAULT_MAX_OPEN_RETRY_SECONDS = 3.0


def exponential_backoff(base: float, failures: int, cap: float) -> float:
    """第 failures 次（1-based）失败后的等待秒数：base * 2^(n-1)，上限 cap。"""
    if base <= 0:
        return 0.0
    cap = max(base, cap)
    attempts = max(1, int(failures))
    # 避免指数过大溢出
    exponent = min(attempts - 1, 30)
    return min(cap, base * (2**exponent))


@dataclass(frozen=True)
class SourceStatus:
    """采样线程当前状态（给界面提示与诊断用）。

    phase：disconnected = 未找到/打不开进程；waiting = 进程已找到但未定位 ShellSpawner
    （菜单/不在对局）；connected = 已定位并在采样。
    """

    pid: Optional[int] = None
    located: bool = False
    in_game: bool = False
    phase: str = CONNECTION_DISCONNECTED
    message: str = "未找到游戏进程"
    exe_path: Optional[str] = None
    version: Optional[str] = None


class MemorySource:
    """后台采样线程 + 进程内共享状态（最新 ShellState、透视开关、采样状态）。"""

    def __init__(
        self,
        pid: Optional[int] = None,
        sample_hz: int = DEFAULT_SAMPLE_HZ,
        rescan_interval: float = DEFAULT_RESCAN_SECONDS,
        max_rescan_interval: Optional[float] = None,
    ):
        self.pid_override = int(pid) if pid else None
        self.sample_hz = max(1, min(200, int(sample_hz)))
        self.rescan_interval = max(0.0, float(rescan_interval))
        self.max_rescan_interval = max(
            self.rescan_interval,
            DEFAULT_MAX_RESCAN_SECONDS if max_rescan_interval is None else float(max_rescan_interval),
        )
        self._tracker = ShellTracker()
        self._debouncer = SampleDebouncer()
        self._lock = threading.Lock()
        self._esp_on = False
        self._state: Optional[ShellState] = None
        self._status = SourceStatus()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        """启动 daemon 采样线程（重复调用无副作用）。"""
        if self.is_running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="memory-source", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """通知采样线程退出并关闭进程句柄。"""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        self._thread = None

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    # ------------------------------------------------------------------ 进程内共享状态
    def latest_state(self) -> Optional[ShellState]:
        """最近一次发布的游戏状态（还没进过对局时为 None）。"""
        with self._lock:
            return self._state

    def status(self) -> SourceStatus:
        with self._lock:
            return self._status

    @property
    def esp_on(self) -> bool:
        with self._lock:
            return self._esp_on

    def set_esp(self, enabled: bool) -> None:
        """切换透视开关：采样线程下一次采样即生效。"""
        with self._lock:
            self._esp_on = bool(enabled)

    def _publish(self, state: ShellState, status: SourceStatus) -> None:
        with self._lock:
            self._state = state
            self._status = status

    def _set_status(self, status: SourceStatus) -> None:
        with self._lock:
            if status != self._status:
                self._status = status

    # ------------------------------------------------------------------ 采样线程
    def _run(self) -> None:
        poll_interval = 1.0 / self.sample_hz
        proc: Optional[ProcessMemory] = None
        mem: Optional[GameMemory] = None
        info: Optional[ProcessInfo] = None
        pid: Optional[int] = None
        next_scan = 0.0
        scan_failures = 0
        next_open = 0.0
        open_failures = 0

        def close_process() -> None:
            nonlocal proc, mem, info, pid, scan_failures
            if proc is not None:
                try:
                    proc.close()
                except Exception:
                    pass
            proc = None
            mem = None
            info = None
            pid = None
            scan_failures = 0
            self._debouncer.reset()
            self._tracker.reset()

        def waiting_status() -> SourceStatus:
            assert pid is not None
            return SourceStatus(
                pid=pid,
                phase=CONNECTION_WAITING,
                message=CONNECTION_LABELS[CONNECTION_WAITING],
                exe_path=info.image_path if info else None,
                version=info.version if info else None,
            )

        try:
            while not self._stop.is_set():
                tick = time.monotonic()
                pids = [self.pid_override] if self.pid_override else find_process_ids(GAME_PROCESS_NAME)
                if not pids:
                    if proc is not None:
                        close_process()
                    next_open = 0.0
                    open_failures = 0
                    self._set_status(
                        SourceStatus(phase=CONNECTION_DISCONNECTED, message="未找到游戏进程")
                    )
                    self._stop.wait(NO_PROCESS_WAIT_SECONDS)
                    continue

                if proc is not None and pid not in pids:
                    # 进程消失/PID 变化：关闭句柄并下一轮重连（清空回合状态，重新 attach）
                    close_process()
                    next_scan = 0.0
                    next_open = 0.0
                    open_failures = 0

                if proc is None:
                    now = time.monotonic()
                    if now < next_open:
                        self._stop.wait(min(max(poll_interval, 0.05), next_open - now))
                        continue
                    candidate = int(pids[0])  # 多实例：取快照枚举到的第一个，保持到它退出
                    try:
                        candidate_proc = ProcessMemory(candidate)
                    except ProcessMemoryError:
                        open_failures += 1
                        next_open = now + exponential_backoff(
                            NO_PROCESS_WAIT_SECONDS, open_failures, DEFAULT_MAX_OPEN_RETRY_SECONDS
                        )
                        self._set_status(
                            SourceStatus(
                                pid=candidate,
                                phase=CONNECTION_DISCONNECTED,
                                message="无法打开游戏进程（权限不足或已退出）",
                            )
                        )
                        self._stop.wait(NO_PROCESS_WAIT_SECONDS)
                        continue
                    candidate_info = probe_process(candidate_proc, candidate)
                    if not candidate_info.supported:
                        try:
                            candidate_proc.close()
                        except Exception:
                            pass
                        open_failures += 1
                        next_open = now + exponential_backoff(
                            NO_PROCESS_WAIT_SECONDS, open_failures, DEFAULT_MAX_OPEN_RETRY_SECONDS
                        )
                        self._set_status(
                            SourceStatus(
                                pid=candidate,
                                phase=CONNECTION_DISCONNECTED,
                                message=candidate_info.reason,
                                exe_path=candidate_info.image_path,
                                version=candidate_info.version,
                            )
                        )
                        self._stop.wait(NO_PROCESS_WAIT_SECONDS)
                        continue
                    proc = candidate_proc
                    pid = candidate
                    info = candidate_info
                    mem = GameMemory(proc)
                    open_failures = 0
                    next_scan = 0.0
                    scan_failures = 0
                    self._tracker.reset()
                    self._debouncer.reset()
                    self._set_status(waiting_status())

                assert mem is not None and pid is not None
                now = time.monotonic()
                if mem.slot is None and now >= next_scan:
                    found = mem.locate()
                    if found:
                        scan_failures = 0
                        next_scan = 0.0
                        self._tracker.reset()
                        self._debouncer.reset()
                        status = waiting_status()
                        self._set_status(
                            SourceStatus(
                                pid=status.pid,
                                located=True,
                                phase=CONNECTION_CONNECTED,
                                message=CONNECTION_LABELS[CONNECTION_CONNECTED],
                                exe_path=status.exe_path,
                                version=status.version,
                            )
                        )
                    else:
                        scan_failures += 1
                        next_scan = now + exponential_backoff(
                            self.rescan_interval, scan_failures, self.max_rescan_interval
                        )
                        self._set_status(waiting_status())
                elif mem.slot is None:
                    # 不在重扫窗口内：保持 waiting 状态（不重复写）
                    self._set_status(waiting_status())

                had_slot = mem.slot is not None
                sample = mem.sample() if had_slot else None
                if had_slot and mem.slot is None:
                    # 连续读失败达到阈值：定位失效，进入 waiting 并安排（退避后的）重扫
                    scan_failures = 0
                    next_scan = time.monotonic() + exponential_backoff(
                        self.rescan_interval, 1, self.max_rescan_interval
                    )
                    self._debouncer.reset()
                    self._set_status(waiting_status())
                stable = self._debouncer.update(sample)
                if stable is not None:
                    state = self._tracker.update(stable, time.time(), self.esp_on)
                    self._publish(
                        state,
                        SourceStatus(
                            pid=pid,
                            located=True,
                            in_game=state.in_game,
                            phase=CONNECTION_CONNECTED,
                            message="对局中" if state.in_game else CONNECTION_LABELS[CONNECTION_CONNECTED],
                            exe_path=info.image_path if info else None,
                            version=info.version if info else None,
                        ),
                    )

                elapsed = time.monotonic() - tick
                if elapsed < poll_interval:
                    self._stop.wait(poll_interval - elapsed)
        finally:
            close_process()
