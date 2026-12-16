"""命令行入口：python -m app [--diagnose] [--config PATH] [--pid N]。

- 不带参数：打开悬浮窗（app/overlay.py 的 run()）。
- --diagnose：只做一次进程/定位/采样诊断并打印当前状态，不打开窗口。
"""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
import time
from pathlib import Path
from typing import Optional


def _describe_sample(sample) -> str:
    if sample is None:
        return "（未采样到：游戏可能不在对局中，或尚未定位到 ShellSpawner）"
    lines = [
        f"  sequenceArray.ap = 0x{sample.ap:x}",
        f"  chamber = {list(sample.chamber)}",
        f"  initial(tempSequence) = {sample.initial}",
        f"  currentRound = {sample.current_round}",
        f"  playerCurrentTurnItemArray = {sample.items}",
        f"  dealer: holding={sample.dealer_holding} mainLoopFinished={sample.main_loop_finished} "
        f"usedItem={sample.dealer_used_item} target={sample.dealer_target!r} knownShell={sample.known_shell!r}",
    ]
    return "\n".join(lines)


def diagnose(config_path: Optional[str] = None, pid: Optional[int] = None) -> int:
    """只做一次进程/定位/采样诊断并打印当前状态，不打开窗口。

    返回 0 表示已定位且采样成功（自动模式可用），1 表示未找到/打不开游戏进程，2 表示定位失败/未采样。
    """
    from .memory import (
        CONNECTION_CONNECTED,
        CONNECTION_DISCONNECTED,
        CONNECTION_WAITING,
        GAME_PROCESS_NAME,
        GameMemory,
        ProcessMemory,
        ProcessMemoryError,
        ShellTracker,
        connection_label,
        find_process_ids,
        probe_process,
    )
    from .overlay import default_config_path, load_config

    config_file = Path(config_path) if config_path else default_config_path()
    config = load_config(config_file)
    print(f"配置文件: {config_file} ({'存在' if config_file.exists() else '不存在，使用默认值'})")
    print(f"数据新鲜度阈值: {config['stale_seconds']}s（另有连接迟滞，短暂过期不会立即断开）")

    pids = [int(pid)] if pid else find_process_ids(GAME_PROCESS_NAME)
    if not pids:
        print(f"未找到游戏进程：{GAME_PROCESS_NAME}")
        print("PID: 无")
        print(f"连接阶段: {connection_label(CONNECTION_DISCONNECTED)}")
        print("定位: 未定位")
        print("结论: 未连接游戏 → 手动模式")
        return 1
    target = pids[0]
    print(f"游戏进程: {GAME_PROCESS_NAME} (pid={target})")
    if len(pids) > 1:
        print(f"匹配进程 PID: {pids}（多实例按枚举顺序取第一个 pid={target}）")
    try:
        proc = ProcessMemory(target)
    except ProcessMemoryError as exc:
        print(f"打开进程失败: {exc}")
        print(f"PID: {target}")
        print(f"连接阶段: {connection_label(CONNECTION_DISCONNECTED)}")
        print("定位: 未定位")
        print("结论: 未连接游戏 → 手动模式")
        return 1
    try:
        info = probe_process(proc, target)
        print(f"可执行文件: {info.image_path or '（读不到，已跳过校验）'}")
        print(f"文件版本: {info.version or '（读不到，已跳过校验）'}")
        if not info.supported:
            print(f"进程校验失败: {info.reason}")
            print(f"PID: {target}")
            print(f"连接阶段: {connection_label(CONNECTION_DISCONNECTED)}")
            print("定位: 未定位")
            print("结论: 未连接游戏 → 手动模式")
            return 1
        mem = GameMemory(proc)
        started = time.time()
        found = mem.locate()
        elapsed = time.time() - started
        print(f"PID: {target}")
        if not found:
            print(f"连接阶段: {connection_label(CONNECTION_WAITING)}")
            print("定位: 否")
            print(f"定位 ShellSpawner.sequenceArray: 失败（扫描 {elapsed:.2f}s）")
            print("  → 游戏可能停在菜单/不在对局，或游戏版本/内存布局已变化。")
            print("结论: 已连接（等待进入对局）→ 手动模式")
            return 2
        slot = mem.slot
        assert slot is not None
        print(f"连接阶段: {connection_label(CONNECTION_CONNECTED)}")
        print("定位: 是")
        print(f"定位成功（扫描 {elapsed:.2f}s）:")
        print(f"  GDScriptInstance members 基址 = 0x{slot.members_base:x}")
        print(f"  tempSequence 槽位 = 0x{slot.temp_slot:x}")
        print(f"  sequenceArray 槽位 = 0x{slot.seq_slot:x}（别名 seq 槽位 = 0x{slot.alias_slot:x}）")
        sample = mem.sample()
        print("当前采样:")
        print(_describe_sample(sample))
        tracker = ShellTracker()
        state = tracker.update(sample, time.time(), esp_on=False)
        print("当前状态（透视关，默认）:")
        print(
            f"  in_game={state.in_game} round_id={state.round_id} phase={state.phase} "
            f"seq={state.seq}"
        )
        print(f"  初始: 实弹 {state.initial.live} / 空包弹 {state.initial.blank}")
        print(f"  剩余: 实弹 {state.remaining.live} / 空包弹 {state.remaining.blank}")
        print(f"  chamber={list(state.chamber)} current={state.current}")
        print(f"  event={state.event}")
        if sample is not None:
            print("结论: 已连接")
            return 0
        print("结论: 定位成功但暂未采样到 → 手动模式")
        return 2
    finally:
        proc.close()


def run_diagnose(config_path: Optional[str] = None, pid: Optional[int] = None) -> int:
    """--diagnose 入口：打包运行（windowed 无控制台）时把结果同时写到 exe 同目录 diagnose.txt。"""
    if not getattr(sys, "frozen", False):
        return diagnose(config_path, pid)
    from .overlay import default_diagnose_path

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = diagnose(config_path, pid)
    text = buffer.getvalue()
    log_path = default_diagnose_path()
    try:
        log_path.write_text(text, encoding="utf-8")
    except OSError as exc:
        text += f"\n写入诊断文件失败（{log_path}）：{exc}\n"
    else:
        text += f"\n诊断结果已写入: {log_path}\n"
    if sys.stdout is not None:
        try:
            sys.stdout.write(text)
        except OSError:
            pass
    return code


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app",
        description="恶魔轮盘记牌器（单机模式，单进程直读内存）",
    )
    parser.add_argument("--diagnose", action="store_true", help="只做一次进程/定位/采样诊断，不打开窗口")
    parser.add_argument("--config", help="config.json 路径（默认：源码运行为项目根目录，打包 exe 为 exe 所在目录）")
    parser.add_argument("--pid", type=int, help="指定游戏进程 PID（默认按进程名查找）")
    args = parser.parse_args(argv)
    if args.diagnose:
        return run_diagnose(args.config, args.pid)
    from .overlay import run

    return run(args.config, args.pid)


if __name__ == "__main__":
    sys.exit(main())
