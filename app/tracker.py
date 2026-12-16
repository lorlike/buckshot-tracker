"""纯逻辑层：手动记牌状态机、下一发概率、事件中文描述、自动/手动数据整合。

不依赖 tkinter，可被 tests/ 直接测试。GUI 只通过 TrackerSession 的公开方法和 snapshot() 取数据。

手动状态模型：
- remaining / initial：实弹、空包弹数量；位置 1 = 当前枪膛（下一发）。
- user_marks：手动标注（位置 -> 类型），也承载自动数据里放大镜/手机的自动标记；
  新回合装填时整轮清空（写一条日志）；同一回合内装填间隙、断线重连/重新 attach 保留；
  同回合内被击发/退弹前移，只有 attach 到新范围时才清理超出范围的标记并提示。
- marks：展示用的有效标记 = 自动标记 叠加 user_marks（手动标注优先）。
- 撤销栈：多步快照，覆盖所有手动操作。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional

from .memory import (
    BLANK,
    CONNECTION_CONNECTED,
    CONNECTION_DISCONNECTED,
    CONNECTION_LABELS,
    CONNECTION_WAITING,
    LIVE,
    SHELL_KINDS,
    Counts,
    ShellState,
    StateEvent,
)

KIND_LABEL = {LIVE: "实弹", BLANK: "空包弹"}
UNKNOWN_LABEL = "未知"
PHASE_LABEL = {
    "idle": "待机",
    "player": "玩家回合",
    "dealer": "庄家回合",
    "item": "使用道具",
    "shop": "商店",
    "unknown": "未知",
}
MAX_UNDO = 200
MAX_LOG = 400


class TrackerError(Exception):
    """用户操作不合法；GUI 捕获后以提示形式展示。"""


class NeedShellType(TrackerError):
    """需要用户先指明当前枪膛里这一发的类型（啤酒 / 逆变器）。"""


class AutoModeError(TrackerError):
    """自动模式已连接，手动标记暂停。"""


@dataclass(frozen=True)
class LogEntry:
    seq: int
    ts: float
    kind: str  # action | event | sync | system | warn
    text: str


@dataclass(frozen=True)
class ShellSlot:
    pos: int  # 1-based，1 = 下一发
    kind: Optional[str]
    known: bool


@dataclass(frozen=True)
class ViewState:
    """一次刷新所需的全部展示数据。"""

    connected: bool
    in_game: bool
    phase: str
    round_id: int
    initial_live: int
    initial_blank: int
    remaining_live: int
    remaining_blank: int
    current: Optional[str]
    probability: Optional[float]
    slots: list[ShellSlot]
    warnings: list[str]
    sync_hint: Optional[str]
    can_undo: bool
    auto_age: Optional[float]
    log: list[LogEntry]

    @property
    def total_remaining(self) -> int:
        return self.remaining_live + self.remaining_blank


def _snapshot_of(tracker: "ManualTracker") -> dict:
    return {
        "initial": tracker.initial,
        "remaining": tracker.remaining,
        "marks": dict(tracker.marks),
        "user_marks": dict(tracker.user_marks),
        "auto_marks": dict(tracker._auto_marks),
        "round_id": tracker.round_id,
        "in_game": tracker.in_game,
    }


class ManualTracker:
    """手动记牌状态机（也被自动数据覆盖写入）。"""

    def __init__(self, clock: Callable[[], float] = time.time):
        self.clock = clock
        self.initial = Counts()
        self.remaining = Counts()
        self.marks: dict[int, str] = {}
        self.user_marks: dict[int, str] = {}
        self._auto_marks: dict[int, str] = {}
        self._auto_round_id: Optional[int] = None
        self._auto_event_id: Optional[int] = None
        self._auto_seq: Optional[int] = None
        self.round_id = 0
        self.in_game = False
        self.log: list[LogEntry] = []
        self._log_seq = 0
        self._undo: list[tuple[str, dict]] = []

    # ------------------------------------------------------------------ 日志
    def log_note(self, kind: str, text: str) -> LogEntry:
        self._log_seq += 1
        entry = LogEntry(self._log_seq, self.clock(), kind, text)
        self.log.append(entry)
        if len(self.log) > MAX_LOG:
            del self.log[: len(self.log) - MAX_LOG]
        return entry

    # ------------------------------------------------------------------ 基本查询
    @property
    def total_remaining(self) -> int:
        return self.remaining.total

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    def count_of(self, kind: str) -> int:
        return self.remaining.live if kind == LIVE else self.remaining.blank

    def next_probability(self) -> Optional[float]:
        """位置 1 已知则 100%/0%，否则 live/(live+blank)；无剩余返回 None。"""
        total = self.total_remaining
        if total <= 0:
            return None
        mark = self.marks.get(1)
        if mark == LIVE:
            return 1.0
        if mark == BLANK:
            return 0.0
        return self.remaining.live / total

    def slots(self) -> list[ShellSlot]:
        return [
            ShellSlot(pos, self.marks.get(pos), pos in self.marks)
            for pos in range(1, self.total_remaining + 1)
        ]

    def warnings(self) -> list[str]:
        out: list[str] = []
        total = self.total_remaining
        if total > 0:
            known_live = sum(1 for v in self.marks.values() if v == LIVE)
            known_blank = sum(1 for v in self.marks.values() if v == BLANK)
            if known_live > self.remaining.live:
                out.append(f"已标记 {known_live} 发实弹，但剩余实弹只有 {self.remaining.live}")
            if known_blank > self.remaining.blank:
                out.append(f"已标记 {known_blank} 发空包弹，但剩余空包弹只有 {self.remaining.blank}")
            if any(pos > total for pos in self.marks):
                out.append("有标记超出当前剩余弹数")
        if total == 0 and self.in_game:
            out.append("弹匣已空，请开始新回合")
        return out

    # ------------------------------------------------------------------ 内部工具
    def _push_undo(self, label: str) -> None:
        self._undo.append((label, _snapshot_of(self)))
        if len(self._undo) > MAX_UNDO:
            del self._undo[0]

    def _restore(self, snap: dict) -> None:
        self.initial = snap["initial"]
        self.remaining = snap["remaining"]
        self.user_marks = dict(snap["user_marks"])
        self._auto_marks = dict(snap["auto_marks"])
        self._apply_effective_marks()
        self.round_id = snap["round_id"]
        self.in_game = snap["in_game"]

    def _require_shells(self) -> None:
        if self.total_remaining <= 0:
            raise TrackerError("弹匣已空，请先开始新回合装填")

    def _check_pos(self, pos: int) -> None:
        self._require_shells()
        if not (1 <= pos <= self.total_remaining):
            raise TrackerError(f"位置 {pos} 超出范围（当前剩余 {self.total_remaining} 发）")

    def _set_remaining(self, live: int, blank: int) -> None:
        self.remaining = Counts(max(0, live), max(0, blank))

    def _remove_current(self) -> None:
        """当前这一发已离开枪膛：后面的位置整体前移一位。"""
        self._shift_marks(self.user_marks, 1)
        self._shift_marks(self._auto_marks, 1)
        self._apply_effective_marks()

    @staticmethod
    def _shift_marks(marks: dict[int, str], delta: int) -> None:
        """把标记整体向枪膛方向前移 delta 位；移出位置 1 之前的标记随之丢弃。"""
        if delta <= 0:
            return
        shifted = {pos - delta: kind for pos, kind in marks.items() if pos - delta >= 1}
        marks.clear()
        marks.update(shifted)

    def _prune_user_marks(self, total: int, context: str) -> None:
        """清理超出当前剩余弹数的手动标注，并写日志提示（仅 attach/重连时用）。"""
        dropped = sorted(pos for pos in self.user_marks if pos > total)
        if not dropped:
            return
        for pos in dropped:
            self.user_marks.pop(pos, None)
        positions = "、".join(str(pos) for pos in dropped)
        self.log_note("warn", f"{context}：清除超出范围的标记（位置 {positions}，当前剩余 {total} 发）")

    def _clear_user_marks_for_new_round(self) -> None:
        """真正的新一轮装填：清空上一回合的全部手动标记，并写一条简短日志。"""
        if not self.user_marks:
            return
        self.user_marks.clear()
        self.log_note("sync", "新回合：已清除上一回合的标记")

    def _after_removal(self) -> None:
        if self.total_remaining == 0:
            self.in_game = False
            self.log_note("action", "弹匣已空，等待新回合装填")

    def _current_or_ask(self, action: str) -> str:
        mark = self.marks.get(1)
        if mark in SHELL_KINDS:
            return mark
        if self.total_remaining == 1:
            return LIVE if self.remaining.live == 1 else BLANK
        raise NeedShellType(f"{action}：当前枪膛子弹未知，请先指定是实弹还是空包弹")

    # ------------------------------------------------------------------ 手动操作
    def new_round(self, live: int, blank: int) -> None:
        live, blank = int(live), int(blank)
        if live < 0 or blank < 0:
            raise TrackerError("装填数量不能为负数")
        if live + blank <= 0:
            raise TrackerError("装填数量必须大于 0")
        self._push_undo("新回合装填")
        self.initial = Counts(live, blank)
        self.remaining = Counts(live, blank)
        self.round_id += 1
        self.in_game = True
        # 新回合保留范围内已有标记；旧自动标记作废，超出新剩余范围的标记清理并提示
        self._auto_marks = {}
        self._auto_round_id = None
        self.log_note("action", f"新回合 #{self.round_id}：装填 实弹 {live} / 空包弹 {blank}")
        self._clear_user_marks_for_new_round()
        self._apply_effective_marks()

    def fire(self, kind: str) -> None:
        if kind not in SHELL_KINDS:
            raise TrackerError(f"未知子弹类型：{kind}")
        self._require_shells()
        if self.count_of(kind) <= 0:
            raise TrackerError(f"剩余{KIND_LABEL[kind]}为 0，无法标记击发")
        mark = self.marks.get(1)
        self._push_undo(f"{KIND_LABEL[kind]}击发")
        if mark is not None and mark != kind:
            self.log_note("warn", f"与已知标记不一致：位置 1 原标记为{KIND_LABEL[mark]}，按{KIND_LABEL[kind]}击发")
        self._set_remaining(
            self.remaining.live - (1 if kind == LIVE else 0),
            self.remaining.blank - (1 if kind == BLANK else 0),
        )
        self._remove_current()
        self.log_note(
            "action",
            f"{KIND_LABEL[kind]}击发 → 剩余 实弹 {self.remaining.live} / 空包弹 {self.remaining.blank}",
        )
        self._after_removal()

    def beer(self, eject: Optional[str] = None) -> None:
        """啤酒：退掉当前一发（不击发），按其类型扣减。"""
        self._require_shells()
        if eject is not None and eject not in SHELL_KINDS:
            raise TrackerError(f"未知子弹类型：{eject}")
        kind = eject if eject is not None else self._current_or_ask("啤酒")
        if self.count_of(kind) <= 0:
            raise TrackerError(f"剩余{KIND_LABEL[kind]}为 0，无法退出{KIND_LABEL[kind]}")
        self._push_undo("啤酒退弹")
        self._set_remaining(
            self.remaining.live - (1 if kind == LIVE else 0),
            self.remaining.blank - (1 if kind == BLANK else 0),
        )
        self._remove_current()
        self.log_note(
            "action",
            f"啤酒：退出一发{KIND_LABEL[kind]} → 剩余 实弹 {self.remaining.live} / 空包弹 {self.remaining.blank}",
        )
        self._after_removal()

    def inverter(self, current: Optional[str] = None) -> None:
        """逆变器：翻转当前枪膛子弹，剩余计数相应调整。"""
        self._require_shells()
        if current is not None and current not in SHELL_KINDS:
            raise TrackerError(f"未知子弹类型：{current}")
        old = current if current is not None else self._current_or_ask("逆变器")
        if self.count_of(old) <= 0:
            raise TrackerError(f"剩余{KIND_LABEL[old]}为 0，与当前子弹为{KIND_LABEL[old]}矛盾，无法逆变")
        new = BLANK if old == LIVE else LIVE
        self._push_undo("逆变器")
        delta = 1 if old == BLANK else -1
        self._set_remaining(self.remaining.live + delta, self.remaining.blank - delta)
        self.user_marks[1] = new
        self._apply_effective_marks()
        self.log_note(
            "action",
            f"逆变器：当前枪膛 {KIND_LABEL[old]}→{KIND_LABEL[new]} → 剩余 实弹 {self.remaining.live} / 空包弹 {self.remaining.blank}",
        )

    def magnifier(self, kind: str) -> None:
        """放大镜：把当前位置 1 标记为已知。"""
        if kind not in SHELL_KINDS:
            raise TrackerError(f"未知子弹类型：{kind}")
        self._require_shells()
        if self.count_of(kind) <= 0:
            raise TrackerError(f"剩余{KIND_LABEL[kind]}为 0，不可能揭示为{KIND_LABEL[kind]}")
        self._push_undo("放大镜")
        self.user_marks[1] = kind
        self._apply_effective_marks()
        self.log_note("action", f"放大镜：第 1 发（当前枪膛）是{KIND_LABEL[kind]}")

    def phone(self, pos: int, kind: str) -> None:
        """手机：揭示第 pos 发（1-based，1 = 当前枪膛）。"""
        if kind not in SHELL_KINDS:
            raise TrackerError(f"未知子弹类型：{kind}")
        try:
            pos = int(pos)
        except (TypeError, ValueError):
            raise TrackerError(f"位置必须是整数：{pos!r}") from None
        self._check_pos(pos)
        if self.count_of(kind) <= 0:
            raise TrackerError(f"剩余{KIND_LABEL[kind]}为 0，不可能揭示为{KIND_LABEL[kind]}")
        self._push_undo(f"手机揭示第 {pos} 发")
        self.user_marks[pos] = kind
        self._apply_effective_marks()
        self.log_note("action", f"手机：第 {pos} 发是{KIND_LABEL[kind]}")

    def set_mark(self, pos: int, kind: str) -> Optional[str]:
        """弹序条左/右键标记：设为 kind；该位置已是 kind 则取消回未知。返回新的标记。

        只改知识标注、不改剩余计数；与剩余数量矛盾由 warnings() 提示。
        """
        if kind not in SHELL_KINDS:
            raise TrackerError(f"未知子弹类型：{kind}")
        try:
            pos = int(pos)
        except (TypeError, ValueError):
            raise TrackerError(f"位置必须是整数：{pos!r}") from None
        self._check_pos(pos)
        self._push_undo(f"标记第 {pos} 发")
        nxt = self._toggle_user_mark(pos, kind)
        self.log_note("action", f"手动标记：第 {pos} 发 → {KIND_LABEL.get(nxt, UNKNOWN_LABEL)}")
        return nxt

    def _toggle_user_mark(self, pos: int, kind: str) -> Optional[str]:
        """在 user_marks 上切换标注（同类型再点取消），并刷新有效标记。"""
        nxt: Optional[str] = None if self.user_marks.get(pos) == kind else kind
        if nxt is None:
            self.user_marks.pop(pos, None)
        else:
            self.user_marks[pos] = nxt
        self._apply_effective_marks()
        return nxt

    def set_auto_mark(self, pos: int, kind: str) -> Optional[str]:
        """自动模式下的手动标注：叠加在自动数据之上，不改剩余计数、不进撤销栈。"""
        if kind not in SHELL_KINDS:
            raise TrackerError(f"未知子弹类型：{kind}")
        try:
            pos = int(pos)
        except (TypeError, ValueError):
            raise TrackerError(f"位置必须是整数：{pos!r}") from None
        self._check_pos(pos)
        nxt = self._toggle_user_mark(pos, kind)
        self.log_note("action", f"手动标记：第 {pos} 发 → {KIND_LABEL.get(nxt, UNKNOWN_LABEL)}")
        return nxt

    def _apply_effective_marks(self) -> None:
        """有效标记 = 自动标记 叠加 手动标注（手动标注优先）。"""
        self.marks = dict(self._auto_marks)
        self.marks.update(self.user_marks)

    def undo(self) -> str:
        if not self._undo:
            raise TrackerError("没有可撤销的操作")
        label, snap = self._undo.pop()
        self._restore(snap)
        self.log_note(
            "action",
            f"撤销：{label} → 剩余 实弹 {self.remaining.live} / 空包弹 {self.remaining.blank}",
        )
        return label

    # ------------------------------------------------------------------ 自动覆盖
    @staticmethod
    def _auto_marks_of(state: ShellState) -> dict[int, str]:
        total = state.remaining.total
        marks: dict[int, str] = {}
        for pos, kind in enumerate(state.chamber[:total], start=1):
            if kind in SHELL_KINDS:
                marks[pos] = kind
        if 1 not in marks and total >= 1 and state.current in SHELL_KINDS:
            marks[1] = state.current
        return marks

    def _sync_user_marks(
        self, state: ShellState, prev_total: int, event_changed: bool, seq_reset: bool
    ) -> None:
        """自动数据变化时维护手动标注：真新回合清空，同回合减弹前移，间隙/重连保留。

        - 真正的新一轮装填（round 变化 + 新的 round_start 事件 + in_game）：清空上一回合
          全部手动标记并写日志（透视开/关一致）；
        - 装填间隙（in_game=false、剩余 0）、首挂/重连/重新 attach（seq 重置或首次同步）：
          保留标记，只在范围装不下时裁剪并提示；
        - 同一回合内剩余减少（击发/退弹）：位置整体前移，移出枪膛的标记丢弃；
        - 最后一发被击发/退弹（总数 1 → 0 且伴随新的 shot/beer 事件）：消耗掉位置 1 的标记。
        """
        total = state.remaining.total
        round_changed = (
            self._auto_round_id is None or state.round_id != self._auto_round_id or seq_reset
        )
        if round_changed:
            true_new_round = (
                state.in_game
                and total > 0
                and not seq_reset
                and self._auto_round_id is not None
                and state.round_id != self._auto_round_id
                and event_changed
                and state.event is not None
                and state.event.type == "round_start"
            )
            if true_new_round:
                self._clear_user_marks_for_new_round()
            elif state.in_game:
                self._prune_user_marks(total, f"同步（round_id {state.round_id}）")
            return
        if state.in_game and total < prev_total:
            self._shift_marks(self.user_marks, prev_total - total)
            return
        if (
            not state.in_game
            and total == 0
            and prev_total == 1
            and event_changed
            and state.event is not None
            and state.event.type in ("shot", "beer")
        ):
            self._shift_marks(self.user_marks, 1)

    def _auto_mark_from_event(self, event: StateEvent, total: int) -> None:
        """把放大镜/手机揭示的结果自动标到 user_marks（等价于用户左/右键标记）。"""
        if total <= 0 or event.value not in SHELL_KINDS:
            return
        if event.type == "magnifier":
            pos = 1
        elif event.type == "phone":
            if event.pos is None:
                return
            try:
                pos = int(event.pos)
            except (TypeError, ValueError):
                return
        else:
            return
        if not (1 <= pos <= total):
            return
        self.user_marks[pos] = event.value

    def apply_auto(self, state: ShellState) -> None:
        """用自动数据覆盖手动状态（契约：自动数据到达时覆盖手动计数）。撤销栈随之清空。

        手动标注（user_marks）跨回合/重连保留，并叠加在自动标记之上。
        """
        prev_total = self.total_remaining
        event_changed = state.event is not None and state.event.id != self._auto_event_id
        if state.event is not None:
            self._auto_event_id = state.event.id
        seq_reset = self._auto_seq is not None and state.seq > 0 and state.seq < self._auto_seq
        if state.seq > 0:
            self._auto_seq = state.seq
        self._sync_user_marks(state, prev_total, event_changed, seq_reset)
        self._auto_marks = self._auto_marks_of(state)
        self._auto_round_id = state.round_id
        self.initial = state.initial
        self.remaining = state.remaining
        self.round_id = state.round_id
        self.in_game = state.in_game
        self._apply_effective_marks()
        self._undo.clear()
        if event_changed and state.in_game and state.event is not None:
            if state.event.type == "inverter":
                self._flip_current_mark()
            else:
                self._auto_mark_from_event(state.event, self.total_remaining)
            self._apply_effective_marks()

    def _flip_current_mark(self) -> None:
        """逆变器翻转当前枪膛：已自动/手动标在位置 1 的已知弹种跟着翻转。"""
        mark = self.user_marks.get(1)
        if mark in SHELL_KINDS:
            self.user_marks[1] = BLANK if mark == LIVE else LIVE


# --------------------------------------------------------------------------- 事件描述


def describe_event(event: StateEvent) -> str:
    """把自动事件翻译成中文日志行（不含「自动」字样）。"""
    value = KIND_LABEL.get(event.value or "", "")
    kind = event.type
    if kind == "shot":
        return f"击发：{value}" if value else "击发"
    if kind == "beer":
        return f"啤酒：退出一发{value}" if value else "啤酒：退出一发子弹"
    if kind == "inverter":
        # 不显示具体翻转结果，避免泄露当前枪膛弹种
        return "逆变器：翻转当前枪膛"
    if kind == "magnifier":
        return f"放大镜：第 1 发（当前枪膛）是{value}" if value else "放大镜：查看当前枪膛"
    if kind == "phone":
        if event.pos is not None and value:
            return f"手机：第 {event.pos} 发是{value}"
        return "手机：请手动标记你看到的那一发"
    if kind == "item":
        return "使用道具"
    if kind == "reload":
        return "重新装填"
    if kind == "round_start":
        return "新回合开始"
    return f"事件 {kind}"


# --------------------------------------------------------------------------- 会话


class TrackerSession:
    """整合自动数据（内存源发布的 ShellState）与手动记牌，产出统一 ViewState。

    连接状态按状态对象的 ts 判断新鲜度：超过 stale_seconds 后先进入迟滞窗口
    （DISCONNECT_GRACE_SECONDS），短暂过期（后台扫描/线程调度抖动）不会立即断开或刷日志；
    连续过期超过 stale_seconds + grace_seconds 才降级为手动模式。
    进程层连接阶段（update_connection）变化时只写一条日志；进程消失时立即降到未连接。
    """

    SYNC_HINT_SECONDS = 2.0
    DISCONNECT_GRACE_SECONDS = 1.5

    def __init__(
        self,
        stale_seconds: float = 3.0,
        clock: Callable[[], float] = time.time,
        grace_seconds: Optional[float] = None,
    ):
        self.clock = clock
        self.stale_seconds = stale_seconds
        self.grace_seconds = (
            self.DISCONNECT_GRACE_SECONDS if grace_seconds is None else max(0.0, float(grace_seconds))
        )
        self.manual = ManualTracker(clock=clock)
        self.auto: Optional[ShellState] = None
        self.connected = False
        self.connection_phase: Optional[str] = None
        self.connection_pid: Optional[int] = None
        self.phase = "unknown"
        self.last_event_id: Optional[int] = None
        self.sync_time: Optional[float] = None
        self.auto_age: Optional[float] = None
        self._last_fresh_time: Optional[float] = None

    # ------------------------------------------------------------------ 连接阶段
    def update_connection(self, phase: str, pid: Optional[int] = None) -> str:
        """接收进程层连接阶段（界面每轮从 MemorySource.status() 取来）。

        仅在阶段/PID 变化时写一条日志；阶段：disconnected / waiting / connected。
        进程消失（disconnected）时立即降级为手动模式；短暂的采样/定位失败（waiting）
        仍保留数据新鲜度的迟滞窗口。
        """
        if phase not in CONNECTION_LABELS:
            phase = CONNECTION_DISCONNECTED
        if phase == self.connection_phase and pid == self.connection_pid:
            return phase
        prev = self.connection_phase
        prev_pid = self.connection_pid
        self.connection_phase = phase
        self.connection_pid = pid
        if prev is None:
            if phase == CONNECTION_DISCONNECTED:
                return phase  # 启动时就是未连接：不写日志（避免启动刷屏）
            prev = CONNECTION_DISCONNECTED  # 启动时已有进程：按从未连接→已连接记录一条
        if phase == prev:
            if phase == CONNECTION_CONNECTED:
                self.manual.log_note(
                    "sync", f"游戏进程已更换（PID {prev_pid} → {pid}）：已连接"
                )
            elif phase == CONNECTION_WAITING:
                self.manual.log_note(
                    "sync", f"检测到游戏进程（PID {pid}）：已连接（等待进入对局）"
                )
            return phase
        if phase == CONNECTION_DISCONNECTED:
            self._drop_connection("游戏进程已退出：未连接（手动模式）")
            return phase
        if phase == CONNECTION_WAITING:
            if prev == CONNECTION_CONNECTED:
                self.manual.log_note("sync", "ShellSpawner 定位失效：已连接（等待进入对局）")
            elif pid is not None:
                self.manual.log_note(
                    "sync", f"检测到游戏进程（PID {pid}）：已连接（等待进入对局）"
                )
            else:
                self.manual.log_note("sync", "已连接（等待进入对局）")
            return phase
        # CONNECTION_CONNECTED
        if self.connected:
            # 已有自动数据（比如短暂失去定位后恢复）：update_auto 不会重复记连接日志
            self.manual.log_note("sync", "已定位 ShellSpawner：已连接")
        # 数据尚未到达时，由 update_auto 在首次收到新鲜状态时记“已连接游戏”
        return phase

    def _drop_connection(self, message: str) -> None:
        """断开自动模式（保留最后一次同步的计数与全部手动标注）。"""
        self.connected = False
        self.phase = "unknown"
        self.auto = None
        self.auto_age = None
        self._last_fresh_time = None
        self.manual.log_note("system", message)

    # ------------------------------------------------------------------ 自动数据
    def update_auto(self, state: Optional[ShellState], now: Optional[float] = None) -> bool:
        """喂入一次最新状态。返回当前是否处于已连接的自动模式。"""
        now = self.clock() if now is None else now
        if self.connection_phase == CONNECTION_DISCONNECTED:
            # 进程已消失：即使旧状态在新鲜期内也不再重新连上
            return False
        fresh = state is not None and state.is_fresh(now, self.stale_seconds)
        if not fresh:
            if self.connected:
                last_fresh = self._last_fresh_time
                if (
                    last_fresh is not None
                    and (now - last_fresh) <= self.stale_seconds + self.grace_seconds
                ):
                    # 迟滞窗口内保持连接，不重复刷日志
                    if self.auto is not None:
                        self.auto_age = max(0.0, now - self.auto.ts)
                    return True
                # 断开期间保留手动标注与最后一次自动标记（user_marks 始终保留，
                # 重连时由新的自动数据整体替换自动标记）
                self._drop_connection("游戏数据已过期，降级为手动模式")
            self.auto_age = None
            return False

        self.auto = state
        self.auto_age = max(0.0, now - state.ts)
        self._last_fresh_time = now
        if not self.connected:
            self.connected = True
            self.manual.log_note("sync", f"已连接游戏（seq {state.seq}）")
        self.phase = state.phase
        new_event = state.event is not None and state.event.id != self.last_event_id
        if new_event:
            assert state.event is not None
            self.last_event_id = state.event.id
            if state.event.type == "round_start":
                self.manual.log_note(
                    "event",
                    f"新回合 #{state.round_id}：实弹 {state.initial.live} / 空包弹 {state.initial.blank}",
                )
            else:
                self.manual.log_note("event", describe_event(state.event))
        self.manual.apply_auto(state)
        self.sync_time = now
        return True

    # ------------------------------------------------------------------ 手动操作（自动模式时暂停）
    def _require_manual(self) -> None:
        if self.connected:
            raise AutoModeError("已连接，手动标记已暂停（断开后恢复）")

    def new_round(self, live: int, blank: int) -> None:
        self._require_manual()
        self.manual.new_round(live, blank)

    def fire(self, kind: str) -> None:
        self._require_manual()
        self.manual.fire(kind)

    def beer(self, eject: Optional[str] = None) -> None:
        self._require_manual()
        self.manual.beer(eject)

    def inverter(self, current: Optional[str] = None) -> None:
        self._require_manual()
        self.manual.inverter(current)

    def magnifier(self, kind: str) -> None:
        self._require_manual()
        self.manual.magnifier(kind)

    def phone(self, pos: int, kind: str) -> None:
        self._require_manual()
        self.manual.phone(pos, kind)

    def set_mark(self, pos: int, kind: str) -> Optional[str]:
        """左/右键标记：自动模式连接时也允许（只作知识标注，不影响自动计数）。"""
        if self.connected:
            return self.manual.set_auto_mark(pos, kind)
        return self.manual.set_mark(pos, kind)

    def undo(self) -> str:
        self._require_manual()
        return self.manual.undo()

    # ------------------------------------------------------------------ 快照
    def snapshot(self, now: Optional[float] = None) -> ViewState:
        now = self.clock() if now is None else now
        m = self.manual
        hint: Optional[str] = None
        if self.connected and self.sync_time is not None and (now - self.sync_time) <= self.SYNC_HINT_SECONDS:
            hint = "已同步游戏数据"
        return ViewState(
            connected=self.connected,
            in_game=m.in_game,
            phase=self.phase if self.connected else "unknown",
            round_id=m.round_id,
            initial_live=m.initial.live,
            initial_blank=m.initial.blank,
            remaining_live=m.remaining.live,
            remaining_blank=m.remaining.blank,
            current=m.marks.get(1) if m.total_remaining > 0 else None,
            probability=m.next_probability(),
            slots=m.slots(),
            warnings=m.warnings(),
            sync_hint=hint,
            can_undo=m.can_undo,
            auto_age=self.auto_age,
            log=list(m.log),
        )
