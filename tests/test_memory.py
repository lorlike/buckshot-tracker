"""内存侧测试：Godot 布局解析与 ShellSpawner 定位、采样、后台采样线程、命令行诊断。

不依赖真实游戏进程；真实进程验证见 python -m app --diagnose 与 README。
"""

from __future__ import annotations

import contextlib
import io
import os
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app.__main__ import diagnose, main
from app.memory import (
    BLANK,
    CONNECTION_CONNECTED,
    CONNECTION_DISCONNECTED,
    CONNECTION_WAITING,
    LIVE,
    SHELLSPAWNER_SEQ_ALIAS_INDEX,
    TYPE_ARRAY,
    TYPE_INT,
    TYPE_NIL,
    TYPE_STRING,
    VARIANT_SIZE,
    Counts,
    GameMemory,
    MemorySource,
    ProcessMemoryError,
    decode_utf32,
    exponential_backoff,
    find_shell_slot,
    probe_process,
    read_string_array,
)
from app.tracker import TrackerSession
from fakes import FakeGodotGame, FakeProcess


class DecodeTests(unittest.TestCase):
    def test_decode_utf32_and_missing(self):
        proc = FakeProcess()
        pointer = proc.alloc(32)
        proc.write(pointer, "live".encode("utf-32-le") + b"\x00\x00\x00\x00")
        self.assertEqual(decode_utf32(proc, pointer, 16), "live")
        self.assertEqual(decode_utf32(proc, 0, 16), "")
        self.assertIsNone(decode_utf32(proc, 0x7FFFFFFF, 16))

    def test_read_string_array_validates_structure(self):
        game = FakeGodotGame(temp=("live", "blank"), seq=("live",))
        self.assertEqual(read_string_array(game.proc, game.temp_ap, shell_only=True), ["live", "blank"])
        self.assertEqual(read_string_array(game.proc, game.seq_ap, shell_only=True), ["live"])
        # typed.type 不匹配
        self.assertIsNone(read_string_array(game.proc, game.temp_ap, allowed_typed=(TYPE_NIL,), shell_only=True))
        # shell_only 拒绝非 live/blank
        bad_ap, _ = game._write_string_array(("handcuffs",), typed=TYPE_STRING)
        self.assertIsNone(read_string_array(game.proc, bad_ap, shell_only=True))
        self.assertEqual(read_string_array(game.proc, bad_ap, shell_only=False), ["handcuffs"])
        # 非法地址
        self.assertIsNone(read_string_array(game.proc, 0x7FFFFFF0, shell_only=True))


class ShellSlotDiscoveryTests(unittest.TestCase):
    def test_finds_shell_spawner_slot(self):
        game = FakeGodotGame(temp=("live", "live", "blank", "blank"), seq=("live", "blank"))
        slot = find_shell_slot(game.proc)
        self.assertIsNotNone(slot)
        self.assertEqual(slot.seq_slot, game.shell_slot_base + VARIANT_SIZE)
        self.assertEqual(slot.temp_slot, game.shell_slot_base)
        self.assertEqual(
            slot.members_base, game.shell_members
        )

    def test_rejects_when_alias_mismatch(self):
        game = FakeGodotGame()
        # 别名 seq 指向 tempSequence（模拟损坏/非 ShellSpawner 结构）
        game._write_variant(
            game.shell_members + SHELLSPAWNER_SEQ_ALIAS_INDEX * VARIANT_SIZE,
            TYPE_ARRAY,
            struct.pack("<Q", game.temp_ap),
        )
        self.assertIsNone(find_shell_slot(game.proc))

    def test_rejects_when_seq_longer_than_temp(self):
        game = FakeGodotGame(temp=("live",), seq=("live", "blank"))
        self.assertIsNone(find_shell_slot(game.proc))

    def test_finds_slot_when_sequence_empty(self):
        game = FakeGodotGame(temp=("live", "live", "blank", "blank"), seq=())
        slot = find_shell_slot(game.proc)
        self.assertIsNotNone(slot)
        self.assertEqual(slot.seq_slot, game.shell_slot_base + VARIANT_SIZE)


class GameMemorySampleTests(unittest.TestCase):
    def test_sample_reads_sequence_initial_items_and_dealer(self):
        game = FakeGodotGame(temp=("live", "live", "blank", "blank"), seq=("live", "blank"))
        game.set_items(("beer", "handsaw"))
        game.set_dealer(holding=True, main_loop_finished=True, used_item=False, target="player", known_shell="live")
        mem = GameMemory(game.proc)
        self.assertTrue(mem.locate())
        sample = mem.sample()
        self.assertIsNotNone(sample)
        self.assertEqual(sample.ap, game.seq_ap)
        self.assertEqual(sample.chamber, ("live", "blank"))
        self.assertEqual(sample.initial, (2, 2))
        self.assertEqual(sample.current_round, 1)
        self.assertEqual(sample.items, ("beer", "handsaw"))
        self.assertIs(sample.dealer_holding, True)
        self.assertIs(sample.main_loop_finished, True)
        self.assertIs(sample.dealer_used_item, False)
        self.assertEqual(sample.dealer_target, "player")
        self.assertEqual(sample.known_shell, "live")

    def test_sample_reads_dialogue_text_and_looping(self):
        game = FakeGodotGame(temp=("live", "blank"), seq=("live", "blank"))
        game.set_dialogue("第二发子弹 ...\n... 实弹。", looping=True)
        mem = GameMemory(game.proc)
        self.assertTrue(mem.locate())
        sample = mem.sample()
        self.assertIsNotNone(sample)
        self.assertEqual(sample.dialogue_text, "第二发子弹 ...\n... 实弹。")
        self.assertIs(sample.dialogue_looping, True)
        game.set_dialogue("第三发子弹\n...  空包弹。", looping=False)
        sample = mem.sample()
        self.assertEqual(sample.dialogue_text, "第三发子弹\n...  空包弹。")
        self.assertIs(sample.dialogue_looping, False)

    def test_sample_reads_current_round(self):
        game = FakeGodotGame(temp=("live", "live", "blank"), seq=("blank",))
        game.set_current_round(6)
        mem = GameMemory(game.proc)
        self.assertTrue(mem.locate())
        sample = mem.sample()
        self.assertIsNotNone(sample)
        self.assertEqual(sample.current_round, 6)
        game.set_current_round(0)
        self.assertIsNone(mem.sample().current_round)

    def test_sample_reflects_mutations(self):
        game = FakeGodotGame(temp=("live", "live", "blank"), seq=("live", "live", "blank"))
        mem = GameMemory(game.proc)
        self.assertTrue(mem.locate())
        self.assertEqual(mem.sample().chamber, ("live", "live", "blank"))
        game.set_sequence(("live", "blank"))
        self.assertEqual(mem.sample().chamber, ("live", "blank"))
        game.set_sequence(("blank",))
        self.assertEqual(mem.sample().chamber, ("blank",))
        game.set_sequence(())
        sample = mem.sample()
        self.assertEqual(sample.chamber, ())
        self.assertEqual(sample.initial, (2, 1))

    def test_invalid_slot_recovers_and_rescans(self):
        game = FakeGodotGame(temp=("live", "blank"), seq=("live", "blank"))
        mem = GameMemory(game.proc)
        self.assertTrue(mem.locate())
        self.assertEqual(mem.sample().chamber, ("live", "blank"))
        # 破坏 sequenceArray 槽位的 Variant 类型
        game._write_variant(game.shell_slot_base + VARIANT_SIZE, TYPE_INT, struct.pack("<q", 0))
        for _ in range(GameMemory.MAX_CONSECUTIVE_FAILURES - 1):
            self.assertIsNotNone(mem.sample())  # 连续失败未到阈值前返回上一次好样本
        self.assertIsNone(mem.sample())
        self.assertIsNone(mem.slot)
        # 修复后可重新定位
        game._write_variant(
            game.shell_slot_base + VARIANT_SIZE, TYPE_ARRAY, struct.pack("<Q", game.seq_ap)
        )
        self.assertTrue(mem.locate())
        self.assertEqual(mem.sample().chamber, ("live", "blank"))


def wait_until(predicate, timeout: float = 3.0, interval: float = 0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class MemorySourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.game = FakeGodotGame(temp=("live", "live", "blank"), seq=("live", "blank"))
        self.pids = [4242]
        patches = [
            mock.patch.dict(os.environ, {"APPDATA": self.tmp.name}),
            mock.patch("app.memory.find_process_ids", side_effect=lambda _name=None: list(self.pids)),
            mock.patch("app.memory.ProcessMemory", side_effect=lambda _pid: self.game.proc),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _start_source(self, **kwargs) -> MemorySource:
        kwargs.setdefault("rescan_interval", 0.01)
        source = MemorySource(sample_hz=200, **kwargs)
        self.addCleanup(source.stop)
        source.start()
        return source

    def test_publishes_state_in_memory_and_creates_no_files(self):
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        state = source.latest_state()
        self.assertTrue(state.in_game)
        self.assertEqual(state.round_id, 1)
        self.assertEqual(state.initial, Counts(2, 1))
        self.assertEqual(state.remaining, Counts(1, 1))
        # 透视默认关：不泄露弹序/枪膛，计数仍是真实值
        self.assertEqual(state.chamber, ())
        self.assertIsNone(state.current)
        self.assertEqual(state.event.type, "round_start")
        self.assertTrue(state.is_fresh(time.time()))
        status = source.status()
        self.assertEqual(status.pid, 4242)
        self.assertTrue(status.located)
        self.assertTrue(status.in_game)
        source.stop()
        self.assertFalse(source.is_running)
        self.assertTrue(self.game.proc.closed)
        # 运行时零残留：不写 shell_state.json / esp_flag.txt 等任何文件
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    def test_esp_toggle_is_in_process_and_takes_effect_on_next_sample(self):
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        self.assertFalse(source.esp_on)

        source.set_esp(True)
        self.assertTrue(source.esp_on)
        self.assertTrue(wait_until(lambda: source.latest_state().chamber == ("live", "blank")))
        on_state = source.latest_state()
        self.assertEqual(on_state.current, LIVE)
        self.assertEqual(on_state.remaining, Counts(1, 1))

        source.set_esp(False)
        self.assertFalse(source.esp_on)
        self.assertTrue(wait_until(lambda: source.latest_state().chamber == ()))
        off_state = source.latest_state()
        self.assertIsNone(off_state.current)
        self.assertEqual(off_state.remaining, Counts(1, 1))

    def test_phone_dialogue_is_parsed_into_phone_event(self):
        self.game.set_dialogue("ROUND TEXT", looping=False)
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        self.game.set_dialogue("SECOND SHELL ...\n... BLANK.", looping=True)
        self.game.set_items(("burner phone",))
        self.assertTrue(
            wait_until(
                lambda: source.latest_state().event is not None
                and source.latest_state().event.type == "phone"
                and source.latest_state().event.pos == 2
            )
        )
        event = source.latest_state().event
        self.assertEqual(event.value, "blank")
        self.assertEqual(event.type, "phone")
        self.assertEqual(event.pos, 2)

    def test_source_feeds_tracker_session_directly(self):
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        session = TrackerSession(stale_seconds=3.0)
        # 透视关：连接自动模式，弹序全部未知，可左右键标注
        self.assertTrue(session.update_auto(source.latest_state()))
        view = session.snapshot()
        self.assertTrue(view.connected)
        self.assertEqual((view.remaining_live, view.remaining_blank), (1, 1))
        self.assertTrue(all(slot.kind is None and not slot.known for slot in view.slots))
        self.assertEqual(session.set_mark(1, BLANK), BLANK)
        self.assertEqual(session.snapshot().probability, 0.0)

        # 进程内打开透视 → 下一次采样直接给出完整弹序（手动标注仍优先）
        source.set_esp(True)
        self.assertTrue(wait_until(lambda: source.latest_state().chamber == ("live", "blank")))
        self.assertTrue(session.update_auto(source.latest_state()))
        view = session.snapshot()
        # 位置 1 仍是手动标注的空包弹（覆盖自动数据的实弹），位置 2 显示自动弹序的空包弹
        self.assertEqual([slot.kind for slot in view.slots], [BLANK, BLANK])
        self.assertEqual(view.probability, 0.0)

    def test_reflects_sequence_change_as_shot_event(self):
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        self.game.set_sequence(("blank",))
        self.assertTrue(
            wait_until(
                lambda: source.latest_state().remaining == Counts(0, 1)
                and source.latest_state().event is not None
                and source.latest_state().event.type == "shot"
            )
        )
        state = source.latest_state()
        self.assertEqual(state.event.value, LIVE)
        self.assertEqual(state.chamber, ())  # 透视仍为关

    def test_waits_for_game_process_and_connects_when_it_appears(self):
        self.pids.clear()
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.status().message == "未找到游戏进程"))
        self.assertIsNone(source.latest_state())

        self.pids.append(4242)
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        self.assertEqual(source.status().pid, 4242)

    def test_game_exit_closes_handle_and_stops_publishing(self):
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        old_state = source.latest_state()
        self.pids.clear()
        self.assertTrue(wait_until(lambda: source.status().pid is None))
        self.assertTrue(self.game.proc.closed)
        status = source.status()
        self.assertEqual(status.phase, CONNECTION_DISCONNECTED)
        self.assertFalse(status.located)
        self.assertFalse(status.in_game)
        # 退出后不再刷新时间戳：保留最后状态，等 UI 侧按新鲜度降级为手动
        time.sleep(0.05)
        self.assertIs(source.latest_state(), old_state)

    def test_open_process_failure_is_reported_without_crashing(self):
        with mock.patch("app.memory.ProcessMemory", side_effect=ProcessMemoryError("denied")):
            source = self._start_source()
            self.assertTrue(wait_until(lambda: "无法打开游戏进程" in source.status().message))
            self.assertIsNone(source.latest_state())
            self.assertTrue(source.is_running)
            source.stop()
            self.assertFalse(source.is_running)

    def test_status_reports_connected_phase_and_probe_details(self):
        path = r"C:\Games\Buckshot Roulette\Buckshot Roulette.exe"
        self.game.proc.image_path_value = path
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        status = source.status()
        self.assertEqual(status.phase, CONNECTION_CONNECTED)
        self.assertEqual(status.pid, 4242)
        self.assertTrue(status.located)
        self.assertTrue(status.in_game)
        self.assertEqual(status.exe_path, path)

    def test_attach_mid_round_snapshot_with_current_round(self):
        # 本轮 2 实 1 空，已打出一发，剩 [live, blank]；currentRound = 3
        self.game.set_current_round(3)
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        state = source.latest_state()
        self.assertTrue(state.in_game)
        self.assertEqual(state.round_id, 3)
        self.assertEqual(state.initial, Counts(2, 1))
        self.assertEqual(state.remaining, Counts(1, 1))
        self.assertEqual(state.chamber, ())  # 透视默认关
        self.assertIsNone(state.current)
        self.assertEqual(state.phase, "player")
        source.set_esp(True)
        self.assertTrue(wait_until(lambda: source.latest_state().chamber == ("live", "blank")))
        state = source.latest_state()
        self.assertEqual(state.current, LIVE)
        self.assertEqual(state.remaining, Counts(1, 1))

    def test_attach_in_lobby_without_shell_spawner_reports_waiting(self):
        proc = FakeProcess()
        with mock.patch("app.memory.ProcessMemory", side_effect=lambda _pid: proc):
            source = self._start_source(rescan_interval=0.02, max_rescan_interval=0.04)
            self.assertTrue(
                wait_until(lambda: source.status().phase == CONNECTION_WAITING)
            )
            status = source.status()
            self.assertEqual(status.pid, 4242)
            self.assertFalse(status.located)
            self.assertIn("等待进入对局", status.message)
            self.assertIsNone(source.latest_state())
            source.stop()
            self.assertTrue(proc.closed)

    def test_attach_during_reload_animation(self):
        self.game.set_sequence(())
        self.game.set_current_round(2)
        source = self._start_source()
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        loading = source.latest_state()
        self.assertFalse(loading.in_game)
        self.assertEqual(loading.remaining, Counts(0, 0))
        # 装填完成：立刻拿到本轮完整快照（initial 来自 tempSequence，round_id 来自 currentRound）
        self.game.set_sequence(("blank",))
        self.assertTrue(
            wait_until(
                lambda: source.latest_state().in_game
                and source.latest_state().remaining == Counts(0, 1)
            )
        )
        state = source.latest_state()
        self.assertEqual(state.round_id, 2)
        self.assertEqual(state.initial, Counts(2, 1))
        self.assertEqual(state.remaining, Counts(0, 1))

    def test_wow64_process_is_rejected(self):
        self.game.proc.is_wow64 = True
        source = self._start_source()
        self.assertTrue(
            wait_until(
                lambda: source.status().phase == CONNECTION_DISCONNECTED
                and "WOW64" in source.status().message
            )
        )
        self.assertIsNone(source.latest_state())
        self.assertTrue(self.game.proc.closed)
        source.stop()

    def test_mismatched_exe_path_is_rejected(self):
        self.game.proc.image_path_value = r"C:\Temp\not-the-game.exe"
        source = self._start_source()
        self.assertTrue(
            wait_until(
                lambda: source.status().phase == CONNECTION_DISCONNECTED
                and "不是" in source.status().message
            )
        )
        self.assertIsNone(source.latest_state())
        self.assertTrue(self.game.proc.closed)
        source.stop()

    def test_backoff_limits_rescans_while_not_located(self):
        proc = FakeProcess()
        calls = []

        def fake_scan(_proc):
            calls.append(time.monotonic())
            return None

        with (
            mock.patch("app.memory.ProcessMemory", side_effect=lambda _pid: proc),
            mock.patch("app.memory.find_shell_slot", side_effect=fake_scan),
        ):
            source = self._start_source(
                rescan_interval=0.02, max_rescan_interval=0.08
            )
            self.assertTrue(wait_until(lambda: len(calls) >= 1))
            time.sleep(0.26)
            # 无退避的 200Hz 轮询会重扫 10+ 次；指数退避（.02/.04/.08 上限）只会有个位数
            self.assertGreaterEqual(len(calls), 2)
            self.assertLessEqual(len(calls), 8)
            source.stop()

    def test_pid_change_reconnects_and_resets_state(self):
        game1 = self.game
        game1.set_current_round(2)
        game2 = FakeGodotGame(temp=("blank", "blank", "live"), seq=("blank",))
        game2.set_current_round(5)

        def open_pid(pid):
            return game1.proc if pid == 111 else game2.proc

        with mock.patch("app.memory.ProcessMemory", side_effect=open_pid):
            self.pids[:] = [111]
            source = self._start_source(rescan_interval=0.02)
            self.assertTrue(wait_until(lambda: source.latest_state() is not None))
            self.assertEqual(source.latest_state().round_id, 2)
            self.pids[:] = [222]
            self.assertTrue(
                wait_until(
                    lambda: source.latest_state().round_id == 5
                    and source.status().pid == 222
                )
            )
            state = source.latest_state()
            self.assertEqual(state.seq, 1)
            self.assertEqual(state.initial, Counts(1, 2))
            self.assertEqual(state.remaining, Counts(0, 1))
            self.assertTrue(state.in_game)
            self.assertTrue(game1.proc.closed)
            self.assertFalse(game2.proc.closed)
            source.stop()

    def test_relocation_after_slot_failure_resets_state(self):
        self.game.set_current_round(3)
        source = self._start_source(rescan_interval=0.02, max_rescan_interval=0.04)
        self.assertTrue(wait_until(lambda: source.latest_state() is not None))
        old = source.latest_state()
        self.assertEqual(old.round_id, 3)
        self.assertEqual(old.remaining, Counts(1, 1))
        # 破坏 sequenceArray 槽位：连续失败 5 次后判定定位失效，进入 waiting 并重新扫描
        self.game._write_variant(
            self.game.shell_slot_base + VARIANT_SIZE, TYPE_INT, struct.pack("<q", 0)
        )
        self.assertTrue(wait_until(lambda: source.status().phase == CONNECTION_WAITING))
        # 修复槽位并模拟这期间又打出一发
        self.game.set_sequence(("blank",))
        self.game._write_variant(
            self.game.shell_slot_base + VARIANT_SIZE, TYPE_ARRAY, struct.pack("<Q", self.game.seq_ap)
        )
        self.assertTrue(
            wait_until(
                lambda: source.status().phase == CONNECTION_CONNECTED
                and source.latest_state().remaining == Counts(0, 1)
            )
        )
        state = source.latest_state()
        self.assertEqual(state.round_id, 3)
        self.assertEqual(state.initial, Counts(2, 1))
        self.assertEqual(state.seq, 1)  # 重新定位后 ShellTracker 重置，从 1 重新计数
        source.stop()


class ProcessProbeTests(unittest.TestCase):
    def test_probe_ignores_unreadable_path_and_version(self):
        class Probe:
            is_wow64 = False

            def image_path(self):
                return None

        info = probe_process(Probe(), 42)
        self.assertTrue(info.supported)
        self.assertIsNone(info.image_path)
        self.assertIsNone(info.version)
        self.assertIsNone(info.path_matches_game)

    def test_probe_matches_game_exe_and_reads_version(self):
        class Probe:
            is_wow64 = False

            def image_path(self):
                return r"D:\Steam\Buckshot Roulette\Buckshot Roulette.exe"

        with mock.patch("app.memory.read_exe_version", return_value="2.2.0.6"):
            info = probe_process(Probe(), 42)
        self.assertTrue(info.supported)
        self.assertTrue(info.path_matches_game)
        self.assertEqual(info.version, "2.2.0.6")

    def test_exponential_backoff_values(self):
        self.assertEqual(exponential_backoff(1.5, 1, 6.0), 1.5)
        self.assertEqual(exponential_backoff(1.5, 2, 6.0), 3.0)
        self.assertEqual(exponential_backoff(1.5, 3, 6.0), 6.0)
        self.assertEqual(exponential_backoff(1.5, 8, 6.0), 6.0)
        self.assertEqual(exponential_backoff(0.0, 3, 6.0), 0.0)


class DiagnoseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "config.json"
        self._env = mock.patch.dict(os.environ, {"APPDATA": self.tmp.name})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _run(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(argv)
        return code, out.getvalue()

    def test_no_game_process_returns_1(self):
        with mock.patch("app.memory.find_process_ids", return_value=[]):
            code, output = self._run(["--diagnose", "--config", str(self.config_path)])
        self.assertEqual(code, 1)
        self.assertIn("未找到游戏进程", output)
        self.assertIn("手动模式", output)
        self.assertIn("连接阶段: 未连接（手动模式）", output)
        self.assertIn("PID: 无", output)
        self.assertIn("定位: 未定位", output)

    def test_open_process_failure_returns_1(self):
        with (
            mock.patch("app.memory.find_process_ids", return_value=[99]),
            mock.patch("app.memory.ProcessMemory", side_effect=ProcessMemoryError("denied")),
        ):
            code, output = self._run(["--diagnose", "--config", str(self.config_path)])
        self.assertEqual(code, 1)
        self.assertIn("打开进程失败", output)

    def test_locate_failure_returns_2(self):
        with (
            mock.patch("app.memory.find_process_ids", return_value=[99]),
            mock.patch("app.memory.ProcessMemory", side_effect=lambda _pid: FakeProcess()),
        ):
            code, output = self._run(["--diagnose", "--config", str(self.config_path)])
        self.assertEqual(code, 2)
        self.assertIn("定位 ShellSpawner.sequenceArray: 失败", output)
        self.assertIn("连接阶段: 已连接（等待进入对局）", output)
        self.assertIn("PID: 99", output)
        self.assertIn("定位: 否", output)

    def test_prints_sample_and_state_when_located(self):
        game = FakeGodotGame(temp=("live", "live", "blank"), seq=("live", "blank"))
        with (
            mock.patch("app.memory.find_process_ids", return_value=[4242]),
            mock.patch("app.memory.ProcessMemory", side_effect=lambda _pid: game.proc),
        ):
            code, output = self._run(["--diagnose", "--config", str(self.config_path)])
        self.assertEqual(code, 0)
        self.assertIn("pid=4242", output)
        self.assertIn("连接阶段: 已连接", output)
        self.assertIn("定位: 是", output)
        self.assertIn("定位成功", output)
        self.assertIn("chamber = ['live', 'blank']", output)
        self.assertIn("currentRound = 1", output)
        self.assertIn("剩余: 实弹 1 / 空包弹 1", output)
        self.assertIn("结论: 已连接", output)
        # 诊断同样不产生任何文件
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])
        self.assertTrue(game.proc.closed)

    def test_pid_option_targets_given_pid(self):
        with (
            mock.patch("app.memory.find_process_ids") as finder,
            mock.patch("app.memory.ProcessMemory", side_effect=ProcessMemoryError("no such pid")) as opener,
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = diagnose(config_path=str(self.config_path), pid=777)
        self.assertEqual(code, 1)
        finder.assert_not_called()
        opener.assert_called_once_with(777)
        self.assertIn("pid=777", out.getvalue())

    def test_wow64_process_returns_1(self):
        proc = FakeProcess()
        proc.is_wow64 = True
        with (
            mock.patch("app.memory.find_process_ids", return_value=[99]),
            mock.patch("app.memory.ProcessMemory", side_effect=lambda _pid: proc),
        ):
            code, output = self._run(["--diagnose", "--config", str(self.config_path)])
        self.assertEqual(code, 1)
        self.assertIn("WOW64", output)
        self.assertIn("连接阶段: 未连接（手动模式）", output)
        self.assertTrue(proc.closed)

    def test_frozen_diagnose_writes_diagnose_txt_next_to_exe(self):
        exe_dir = Path(self.tmp.name) / "dist"
        exe_dir.mkdir()
        fake_exe = exe_dir / "BuckshotTracker.exe"
        with (
            mock.patch("sys.frozen", True, create=True),
            mock.patch("sys.executable", str(fake_exe)),
            mock.patch("app.memory.find_process_ids", return_value=[]),
        ):
            code, output = self._run(["--diagnose"])
        self.assertEqual(code, 1)
        log_path = exe_dir / "diagnose.txt"
        self.assertTrue(log_path.exists())
        content = log_path.read_text(encoding="utf-8")
        self.assertIn("未找到游戏进程", content)
        self.assertIn("未连接游戏 → 手动模式", content)
        self.assertIn(str(exe_dir / "config.json"), content)  # 打包时默认配置在 exe 同目录
        self.assertIn(f"诊断结果已写入: {log_path}", output)
        self.assertEqual([p.name for p in exe_dir.iterdir()], ["diagnose.txt"])

    def test_multiple_instances_notes_first_pid(self):
        game = FakeGodotGame(temp=("live", "blank"), seq=("live", "blank"))
        with (
            mock.patch("app.memory.find_process_ids", return_value=[111, 222]),
            mock.patch("app.memory.ProcessMemory", side_effect=lambda _pid: game.proc),
        ):
            code, output = self._run(["--diagnose", "--config", str(self.config_path)])
        self.assertEqual(code, 0)
        self.assertIn("多实例", output)
        self.assertIn("pid=111", output)


if __name__ == "__main__":
    unittest.main()
