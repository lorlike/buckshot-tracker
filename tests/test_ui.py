"""界面侧测试：config.json 读写、热键解析与注册、Win32 鼠标穿透、GUI 冒烟。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.memory import (
    BLANK,
    CONNECTION_CONNECTED,
    CONNECTION_DISCONNECTED,
    CONNECTION_LABELS,
    CONNECTION_WAITING,
    LIVE,
    Counts,
    ShellState,
    SourceStatus,
    StateEvent,
)
from app.overlay import (
    DEFAULT_CONFIG,
    DEFAULT_HOTKEYS,
    MOD_ALT,
    MOD_CONTROL,
    MOD_SHIFT,
    MOD_WIN,
    WS_EX_LAYERED,
    WS_EX_TRANSPARENT,
    ChoiceDialog,
    HotkeyListener,
    NewRoundDialog,
    OverlayApp,
    PhoneDialog,
    app_dir,
    default_config_path,
    default_diagnose_path,
    enable_dpi_awareness,
    format_hotkey,
    get_ex_style,
    is_click_through,
    load_config,
    merge_config,
    parse_hotkey,
    save_config,
    set_click_through,
    slot_pos_at,
    toplevel_hwnds,
)
from app.tracker import TrackerSession

try:
    import tkinter as tk

    _probe = tk.Tk()
    _probe.destroy()
    TK_AVAILABLE = True
except Exception:  # pragma: no cover - 无显示环境
    TK_AVAILABLE = False


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"

    def test_missing_file_returns_defaults(self):
        cfg = load_config(self.path)
        self.assertEqual(cfg, DEFAULT_CONFIG)
        self.assertEqual(cfg["hotkeys"]["live"], "F1")
        self.assertEqual(cfg["window"]["width"], 360)
        self.assertEqual(cfg["poll_hz"], 10)
        self.assertEqual(cfg["stale_seconds"], 3.0)
        self.assertNotIn("state_path", cfg)  # 单进程直读内存，不再有状态文件路径配置

    def test_corrupt_file_returns_defaults(self):
        self.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(load_config(self.path), DEFAULT_CONFIG)

    def test_partial_override_keeps_other_defaults(self):
        self.path.write_text(
            json.dumps({"window": {"x": 200, "log_expanded": False}, "hotkeys": {"live": "ctrl+1"}}),
            encoding="utf-8",
        )
        cfg = load_config(self.path)
        self.assertEqual(cfg["window"]["x"], 200)
        self.assertEqual(cfg["window"]["y"], DEFAULT_CONFIG["window"]["y"])
        self.assertFalse(cfg["window"]["log_expanded"])
        self.assertEqual(cfg["hotkeys"]["live"], "ctrl+1")
        self.assertEqual(cfg["hotkeys"]["quit"], DEFAULT_HOTKEYS["quit"])

    def test_wrong_types_fall_back_to_defaults(self):
        cfg = merge_config(
            {
                "poll_hz": "fast",
                "stale_seconds": "3",
                "window": {"x": "left", "width": 400, "alpha": 0.5},
                "hotkeys": {"live": 7, "unknown_action": "F11"},
                "garbage_key": 1,
            }
        )
        self.assertEqual(cfg["poll_hz"], 10)
        self.assertEqual(cfg["stale_seconds"], 3.0)
        self.assertEqual(cfg["window"]["x"], DEFAULT_CONFIG["window"]["x"])
        self.assertEqual(cfg["window"]["width"], 400)
        self.assertEqual(cfg["window"]["alpha"], 0.5)
        self.assertEqual(cfg["hotkeys"]["live"], "F1")
        self.assertNotIn("unknown_action", cfg["hotkeys"])
        self.assertNotIn("garbage_key", cfg)

    def test_non_dict_root_falls_back(self):
        self.assertEqual(merge_config([1, 2, 3]), DEFAULT_CONFIG)
        self.assertEqual(merge_config(None), DEFAULT_CONFIG)

    def test_save_and_load_roundtrip(self):
        cfg = load_config(self.path)
        cfg["window"]["x"] = 321
        cfg["window"]["y"] = 123
        cfg["hotkeys"]["live"] = "F11"
        save_config(cfg, self.path)
        reloaded = load_config(self.path)
        self.assertEqual(reloaded["window"]["x"], 321)
        self.assertEqual(reloaded["window"]["y"], 123)
        self.assertEqual(reloaded["hotkeys"]["live"], "F11")

    def test_save_is_atomic_and_leaves_no_tmp(self):
        save_config(load_config(self.path), self.path)
        names = sorted(p.name for p in Path(self.tmp.name).iterdir())
        self.assertEqual(names, ["config.json"])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["poll_hz"], 10)

    def test_save_drops_unknown_keys(self):
        save_config({"window": {"x": 5}, "hack": True}, self.path)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("hack", data)
        self.assertEqual(data["window"]["x"], 5)

    def test_default_esp_hotkey_is_f11(self):
        self.assertEqual(DEFAULT_HOTKEYS["esp"], "F11")

    def test_default_config_path_is_repo_root(self):
        path = default_config_path()
        self.assertEqual(path.name, "config.json")
        self.assertEqual(path.parent.name, "buckshot-tracker-hook")
        self.assertFalse(getattr(sys, "frozen", False))

    def test_frozen_paths_use_exe_directory(self):
        fake_exe = Path(self.tmp.name) / "dist" / "BuckshotTracker.exe"
        bundle_dir = Path(self.tmp.name) / "_MEI12345" / "app"
        with (
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(sys, "executable", str(fake_exe)),
            mock.patch("app.overlay.__file__", str(bundle_dir / "overlay.py")),
        ):
            self.assertEqual(app_dir(), fake_exe.parent)
            self.assertEqual(default_config_path(), fake_exe.parent / "config.json")
            self.assertEqual(default_diagnose_path(), fake_exe.parent / "diagnose.txt")


class ParseHotkeyTests(unittest.TestCase):
    def test_function_keys(self):
        self.assertEqual(parse_hotkey("F1"), (0, 0x70))
        self.assertEqual(parse_hotkey("f9"), (0, 0x78))
        self.assertEqual(parse_hotkey("F12"), (0, 0x7B))
        self.assertEqual(parse_hotkey("F24"), (0, 0x87))

    def test_modifier_combinations(self):
        self.assertEqual(parse_hotkey("ctrl+shift+1"), (MOD_CONTROL | MOD_SHIFT, 0x31))
        self.assertEqual(parse_hotkey("Alt+Q"), (MOD_ALT, ord("Q")))
        self.assertEqual(parse_hotkey("win+ctrl+a"), (MOD_WIN | MOD_CONTROL, ord("A")))
        self.assertEqual(parse_hotkey(" control + F2 "), (MOD_CONTROL, 0x71))

    def test_named_keys(self):
        self.assertEqual(parse_hotkey("num5"), (0, 0x65))
        self.assertEqual(parse_hotkey("insert"), (0, 0x2D))
        self.assertEqual(parse_hotkey("ctrl+space"), (MOD_CONTROL, 0x20))

    def test_invalid_specs_raise(self):
        for spec in ("", "   ", "ctrl", "ctrl+", "ctrl+shift", "F25", "ctrl+a+b", "nosuchkey", None):
            with self.subTest(spec=spec):
                with self.assertRaises(ValueError):
                    parse_hotkey(spec)

    def test_format_hotkey(self):
        self.assertEqual(format_hotkey("ctrl+shift+f1"), "Ctrl+Shift+F1")
        self.assertEqual(format_hotkey("F9"), "F9")
        self.assertEqual(format_hotkey("alt+q"), "Alt+Q")
        self.assertEqual(format_hotkey("num5"), "Num5")
        self.assertEqual(format_hotkey("nonsense+bad+bad"), "nonsense+bad+bad")
        self.assertEqual(format_hotkey(""), "")


@unittest.skipUnless(sys.platform == "win32", "RegisterHotKey 仅在 Windows 上可用")
class HotkeyListenerTests(unittest.TestCase):
    def test_invalid_spec_is_reported_and_valid_one_registers(self):
        listener = HotkeyListener({"bad": "ctrl+", "ok": "ctrl+alt+shift+f11"})
        listener.start()
        try:
            self.assertIn("bad", listener.failures)
            if "ok" not in listener.registered:
                self.skipTest(f"组合键不可用：{listener.failures.get('ok')}")
            self.assertEqual(listener.poll(), [])
        finally:
            listener.stop()

    def test_empty_spec_is_skipped_silently(self):
        listener = HotkeyListener({"new_round": ""})
        listener.start()
        try:
            self.assertEqual(listener.failures, {})
            self.assertEqual(listener.registered, {})
        finally:
            listener.stop()

    def test_empty_spec_skips_fallbacks_too(self):
        listener = HotkeyListener({"quit": ""}, {"quit": ["ctrl+alt+shift+f10"]})
        listener.start()
        try:
            self.assertEqual(listener.registered, {})
            self.assertEqual(listener.fallback_used, {})
            self.assertEqual(listener.failures, {})
        finally:
            listener.stop()

    def test_fallback_used_when_primary_spec_is_invalid(self):
        listener = HotkeyListener({"quit": "ctrl+"}, {"quit": ["ctrl+alt+shift+f10"]})
        listener.start()
        try:
            if "quit" not in listener.registered:
                self.skipTest(f"备用键不可用：{listener.failures.get('quit')}")
            self.assertEqual(listener.registered["quit"], "ctrl+alt+shift+f10")
            self.assertEqual(listener.fallback_used.get("quit"), "ctrl+alt+shift+f10")
            self.assertEqual(listener.failures, {})
        finally:
            listener.stop()

    def test_fallback_unused_when_primary_works(self):
        listener = HotkeyListener({"quit": "ctrl+alt+shift+f11"}, {"quit": ["ctrl+alt+shift+f10"]})
        listener.start()
        try:
            if "quit" not in listener.registered:
                self.skipTest(f"主热键不可用：{listener.failures.get('quit')}")
            self.assertEqual(listener.registered["quit"], "ctrl+alt+shift+f11")
            self.assertEqual(listener.fallback_used, {})
        finally:
            listener.stop()

    def test_stop_releases_hotkeys(self):
        binding = {"ok": "ctrl+alt+shift+f12"}
        first = HotkeyListener(binding)
        first.start()
        if "ok" not in first.registered:
            first.stop()
            self.skipTest(f"组合键不可用：{first.failures.get('ok')}")
        first.stop()
        second = HotkeyListener(binding)
        second.start()
        try:
            self.assertIn("ok", second.registered)
        finally:
            second.stop()


def _make_tk():
    try:
        root = tk.Tk()
    except Exception as exc:  # pragma: no cover - 无显示环境
        raise unittest.SkipTest(f"Tk 不可用：{exc}")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.94)
    root.geometry("200x100+10+10")
    root.update()
    return root


@unittest.skipUnless(sys.platform == "win32", "Win32 样式仅 Windows 可用")
class ClickThroughTests(unittest.TestCase):
    def setUp(self):
        self.root = _make_tk()
        self.addCleanup(self.root.destroy)

    def test_enable_and_disable_click_through(self):
        self.assertFalse(is_click_through(self.root))
        self.assertTrue(set_click_through(self.root, True))
        self.assertTrue(is_click_through(self.root))
        # wrapper（父窗口）必须同时带 WS_EX_LAYERED 与 WS_EX_TRANSPARENT
        wrapper_style = get_ex_style(toplevel_hwnds(self.root)[-1])
        self.assertTrue(wrapper_style & WS_EX_LAYERED)
        self.assertTrue(wrapper_style & WS_EX_TRANSPARENT)

        self.assertTrue(set_click_through(self.root, False))
        self.assertFalse(is_click_through(self.root))
        wrapper_style = get_ex_style(toplevel_hwnds(self.root)[-1])
        self.assertFalse(wrapper_style & WS_EX_TRANSPARENT)
        self.assertTrue(wrapper_style & WS_EX_LAYERED)  # -alpha 仍然生效

    def test_repeated_toggle_is_idempotent(self):
        for _ in range(3):
            set_click_through(self.root, True)
            self.assertTrue(is_click_through(self.root))
            set_click_through(self.root, False)
            self.assertFalse(is_click_through(self.root))

    def test_dpi_awareness_call_does_not_raise(self):
        self.assertIsInstance(enable_dpi_awareness(), bool)


class FakeSource:
    """不碰真实进程内存的内存源替身：只保存最新状态与进程内透视开关。"""

    def __init__(self):
        self._state = None
        self._esp = False
        self._status = SourceStatus()
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def latest_state(self):
        return self._state

    def publish(self, state):
        self._state = state
        if state is not None:
            self._status = SourceStatus(
                pid=4242,
                located=True,
                in_game=state.in_game,
                phase=CONNECTION_CONNECTED,
                message="对局中" if state.in_game else "已连接",
            )

    def set_status(self, phase, pid=None, *, located=False, in_game=False, message=""):
        self._status = SourceStatus(
            pid=pid,
            located=located,
            in_game=in_game,
            phase=phase,
            message=message or CONNECTION_LABELS[phase],
        )
        if phase == CONNECTION_DISCONNECTED:
            self._state = None

    def set_esp(self, enabled):
        self._esp = bool(enabled)

    @property
    def esp_on(self):
        return self._esp

    def status(self):
        return self._status


def make_state(
    ts,
    *,
    seq=1,
    in_game=True,
    round_id=1,
    initial=(2, 3),
    remaining=(2, 3),
    chamber=(),
    current=None,
    phase="player",
    event=None,
) -> ShellState:
    return ShellState(
        ts=ts,
        seq=seq,
        in_game=in_game,
        round_id=round_id,
        initial=Counts(*initial),
        remaining=Counts(*remaining),
        chamber=tuple(chamber),
        current=current,
        phase=phase,
        event=event,
    )


@unittest.skipUnless(TK_AVAILABLE, "Tk 不可用")
class OverlaySmokeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.config_path = base / "config.json"
        config = load_config(self.config_path)
        # 全部清空后再设测试用的组合键：不注册 F 区热键，避免干扰正在运行的游戏/记牌器实例
        config["hotkeys"] = {key: "" for key in DEFAULT_HOTKEYS}
        config["hotkeys"].update(
            {
                "live": "ctrl+alt+shift+f1",
                "click_through": "ctrl+alt+shift+f9",
                "esp": "ctrl+alt+shift+f11",
                "quit": "ctrl+alt+shift+f12",
            }
        )
        config["window"].update({"x": 40, "y": 40, "log_expanded": True, "click_through": False})
        save_config(config, self.config_path)

        self.root = tk.Tk()
        self.addCleanup(self._destroy_root)
        self.session = TrackerSession(stale_seconds=3.0)
        self.source = FakeSource()
        self.app = OverlayApp(self.root, load_config(self.config_path), self.session, self.source, self.config_path)
        self.app.start()
        self.root.update()

    def _destroy_root(self):
        try:
            if not self.app._closing:
                self.app._quit()
        except Exception:
            try:
                self.root.destroy()
            except Exception:
                pass

    def _labels(self):
        self.app._refresh()
        self.root.update()
        return {
            "status": self.app.status_label.cget("text"),
            "live": self.app.stat_live.cget("text"),
            "blank": self.app.stat_blank.cget("text"),
            "total": self.app.stat_total.cget("text"),
            "prob": self.app.prob_label.cget("text"),
            "round": self.app.round_label.cget("text"),
            "hint": self.app.hint_label.cget("text"),
        }

    def test_starts_in_manual_mode_with_empty_chamber(self):
        labels = self._labels()
        self.assertEqual(labels["status"], "未连接（手动模式）")
        self.assertEqual(labels["total"], "0")
        self.assertEqual(labels["prob"], "—")
        self.assertIn("手动模式", labels["hint"])
        self.assertEqual(str(self.app._buttons["live"].cget("state")), tk.DISABLED)
        self.assertEqual(str(self.app._buttons["undo"].cget("state")), tk.DISABLED)
        self.assertEqual(str(self.app._buttons["new_round"].cget("state")), tk.NORMAL)

    def test_manual_round_updates_labels_and_buttons(self):
        self.session.new_round(4, 3)
        labels = self._labels()
        self.assertEqual((labels["live"], labels["blank"], labels["total"]), ("4", "3", "7"))
        self.assertEqual(labels["prob"], "57.1%（4/7）")
        self.assertIn("回合 #1", labels["round"])
        self.assertEqual(str(self.app._buttons["live"].cget("state")), tk.NORMAL)
        # 新回合本身可撤销
        self.assertEqual(str(self.app._buttons["undo"].cget("state")), tk.NORMAL)
        self.assertGreater(len(self.app.chamber_canvas.find_all()), 0)

        self.app._dispatch("magnifier_live")
        self.assertEqual(self._labels()["prob"], "100.0%（已确认实弹）")
        self.assertEqual(str(self.app._buttons["undo"].cget("state")), tk.NORMAL)

        self.app._dispatch("live")
        labels = self._labels()
        self.assertEqual((labels["live"], labels["blank"], labels["total"]), ("3", "3", "6"))

        self.app._dispatch("undo")
        self.assertEqual(self._labels()["live"], "4")

    def test_chamber_left_and_right_click_marks(self):
        self.session.new_round(2, 2)
        self._labels()
        # 左键：未知 → 实弹
        self.app._on_chamber_click(SimpleNamespace(x=10, y=10))  # 位置 1
        self.root.update()
        self.assertEqual(self.session.manual.marks.get(1), LIVE)
        self.assertEqual(self._labels()["prob"], "100.0%（已确认实弹）")
        # 再左键：取消回未知
        self.app._on_chamber_click(SimpleNamespace(x=10, y=10))
        self.assertNotIn(1, self.session.manual.marks)
        # 右键：未知 → 空包弹
        self.app._on_chamber_right_click(SimpleNamespace(x=10, y=10))
        self.root.update()
        self.assertEqual(self.session.manual.marks.get(1), BLANK)
        self.assertEqual(self._labels()["prob"], "0.0%（已确认空包弹）")
        # 左键点空包弹格 → 改为实弹；右键点实弹格 → 改为空包弹
        self.app._on_chamber_click(SimpleNamespace(x=10, y=10))
        self.assertEqual(self.session.manual.marks.get(1), LIVE)
        self.app._on_chamber_right_click(SimpleNamespace(x=10, y=10))
        self.assertEqual(self.session.manual.marks.get(1), BLANK)
        # 再右键：取消回未知
        self.app._on_chamber_right_click(SimpleNamespace(x=10, y=10))
        self.assertNotIn(1, self.session.manual.marks)
        # 标记不改剩余计数
        self.assertEqual(self.session.manual.remaining, Counts(2, 2))

    def test_chamber_mark_position_3_with_left_click(self):
        self.session.new_round(2, 2)
        self._labels()
        self.app._on_chamber_click(SimpleNamespace(x=69, y=10))  # 第 3 格
        self.root.update()
        self.assertEqual(self.session.manual.marks.get(3), LIVE)
        self.assertNotIn(1, self.session.manual.marks)

    def test_slot_pos_at_maps_canvas_coordinates(self):
        self.assertEqual(slot_pos_at(10, 10), 1)
        self.assertEqual(slot_pos_at(69, 10), 3)
        self.assertEqual(slot_pos_at(10, 41), 13)  # 第二行第一格
        self.assertEqual(slot_pos_at(0, 0), 1)  # 负坐标夹到 1

    def test_chamber_hover_shows_mark_tooltip(self):
        self.session.new_round(2, 2)
        self._labels()
        self.app._on_chamber_enter()
        self.root.update()
        hint = self.app.hint_label.cget("text")
        self.assertIn("左键=实弹", hint)
        self.assertIn("右键=空包弹", hint)
        self.app._on_chamber_leave()
        self.root.update()
        self.assertIn("手动模式", self.app.hint_label.cget("text"))

    def test_advanced_buttons_collapsed_by_default_and_toggle(self):
        self.assertFalse(self.app.advanced_expanded)
        self.assertFalse(self.app.advanced_frame.winfo_ismapped())
        self.assertEqual(self.app.more_button.cget("text"), "更多▸")
        # 高级按钮仍存在（代码保留），只是默认不占主界面
        for key in ("live", "blank", "beer", "inverter", "magnifier_live", "magnifier_blank", "phone"):
            self.assertIn(key, self.app._buttons)
        self.app._toggle_advanced()
        self.root.update()
        self.assertTrue(self.app.advanced_expanded)
        self.assertTrue(self.app.advanced_frame.winfo_ismapped())
        self.assertEqual(self.app.more_button.cget("text"), "更多▾")
        self.app._toggle_advanced()
        self.root.update()
        self.assertFalse(self.app.advanced_frame.winfo_ismapped())

    def test_chamber_click_outside_slots_is_ignored(self):
        self.session.new_round(2, 2)
        self._labels()
        self.app._on_chamber_click(SimpleNamespace(x=10, y=10))  # 位置 1 → live
        self.app._on_chamber_click(SimpleNamespace(x=340, y=10))  # 第 13 格，超出 4 发
        self.assertEqual(self.session.manual.marks, {1: LIVE})

    def test_auto_state_switches_mode_and_disables_manual_buttons(self):
        self.session.new_round(4, 3)
        state = make_state(
            time.time(),
            seq=7,
            round_id=2,
            initial=(4, 3),
            remaining=(2, 3),
            chamber=(LIVE, None, BLANK, LIVE, BLANK),
            current=LIVE,
            phase="dealer",
            event=StateEvent(1, "shot", LIVE, None),
        )
        self.session.update_auto(state)
        labels = self._labels()
        self.assertEqual(labels["status"], "已连接")
        self.assertEqual((labels["live"], labels["blank"], labels["total"]), ("2", "3", "5"))
        self.assertEqual(labels["prob"], "100.0%（已确认实弹）")
        self.assertIn("庄家回合", labels["round"])
        self.assertIn("已同步游戏数据", labels["hint"])
        self.assertEqual(str(self.app._buttons["live"].cget("state")), tk.DISABLED)
        self.assertEqual(str(self.app._buttons["new_round"].cget("state")), tk.DISABLED)
        # 自动模式下左右键标注仍可用，且不改剩余计数
        self.app._on_chamber_right_click(SimpleNamespace(x=10, y=10))  # 位置 1 → 空包弹
        self.root.update()
        self.assertEqual(self.session.manual.marks.get(1), BLANK)
        self.assertEqual((self._labels()["live"], self._labels()["blank"]), ("2", "3"))
        self.assertEqual(self._labels()["prob"], "0.0%（已确认空包弹）")
        # 再右键取消标注，回到自动数据的实弹
        self.app._on_chamber_right_click(SimpleNamespace(x=10, y=10))
        self.root.update()
        self.assertEqual(self.session.manual.marks.get(1), LIVE)
        self.assertEqual(self._labels()["prob"], "100.0%（已确认实弹）")

    def test_auto_marks_survive_round_end_gap_then_cleared_on_new_round(self):
        def feed(seq, round_id, remaining, in_game=True, phase="player", event=None):
            self.session.update_auto(
                make_state(
                    time.time(),
                    seq=seq,
                    round_id=round_id,
                    initial=(2, 3),
                    remaining=remaining,
                    in_game=in_game,
                    phase=phase,
                    event=event,
                )
            )

        feed(1, 3, (2, 3))
        self._labels()
        self.app._on_chamber_click(SimpleNamespace(x=34, y=10))  # 位置 2 → 实弹
        self.root.update()
        self.assertEqual(self.session.manual.user_marks, {2: LIVE})
        # 回合结束：in_game=false、剩余 0/0（装填动画/间隙），标记不能丢
        feed(2, 3, (0, 0), in_game=False, phase="idle")
        self.assertEqual(self.session.manual.user_marks, {2: LIVE})
        # 下一回合装填完成：真正的新回合清空上一回合全部标记并写日志
        feed(
            3,
            4,
            (2, 2),
            event=StateEvent(2, "round_start", None, None),
        )
        self._labels()
        self.assertEqual(self._labels()["total"], "4")
        self.assertEqual(self.session.manual.user_marks, {})
        self.assertEqual(self.session.snapshot().slots[1].kind, None)
        content = self.app.log_text.get("1.0", "end")
        self.assertIn("新回合：已清除上一回合的标记", content)

    def test_log_widget_accumulates_entries(self):
        self.session.new_round(2, 2)
        self.app._dispatch("live")
        self.root.update()
        content = self.app.log_text.get("1.0", "end")
        self.assertIn("新回合 #1", content)
        self.assertIn("实弹击发", content)

    def test_log_collapse_and_expand(self):
        self.app._toggle_log()
        self.root.update()
        self.assertFalse(self.app.log_expanded)
        self.assertEqual(self.app.log_button.cget("text"), "日志▸")
        self.app._toggle_log()
        self.root.update()
        self.assertTrue(self.app.log_expanded)
        self.assertEqual(self.app.log_button.cget("text"), "日志▾")

    def test_click_through_toggle(self):
        self.app._dispatch("click_through")
        self.root.update()
        self.assertTrue(self.app.click_through)
        self.assertTrue(is_click_through(self.root))
        self.assertEqual(self.app.ct_button.cget("text"), "穿透 开")
        self.app._dispatch("click_through")
        self.root.update()
        self.assertFalse(self.app.click_through)
        self.assertFalse(is_click_through(self.root))
        self.assertEqual(self.app.ct_button.cget("text"), "穿透 关")

    def test_visibility_toggle(self):
        self.app._dispatch("toggle_visible")
        self.root.update()
        self.assertTrue(self.app.hidden)
        self.app._dispatch("toggle_visible")
        self.root.update()
        self.assertFalse(self.app.hidden)

    def test_phone_dialog_validation(self):
        dialog = PhoneDialog(self.root, self.app, max_pos=5)
        dialog.pos_var.set("9")
        dialog._confirm()
        self.assertIsNone(dialog.result)
        self.assertIn("1 ~ 5", dialog.error_label.cget("text"))

        dialog.pos_var.set("abc")
        dialog._confirm()
        self.assertIn("整数", dialog.error_label.cget("text"))

        dialog.pos_var.set("3")
        dialog.kind_var.set(BLANK)
        dialog._confirm()
        self.assertEqual(dialog.result, (3, BLANK))
        self.root.update()

    def test_new_round_dialog_validation(self):
        dialog = NewRoundDialog(self.root, self.app, 4, 3)
        dialog.live_var.set("0")
        dialog.blank_var.set("0")
        dialog._confirm()
        self.assertIsNone(dialog.result)
        self.assertIn("大于 0", dialog.error_label.cget("text"))

        dialog.live_var.set("-1")
        dialog.blank_var.set("2")
        dialog._confirm()
        self.assertIn("负数", dialog.error_label.cget("text"))

        dialog.live_var.set("3")
        dialog.blank_var.set("2")
        dialog._confirm()
        self.assertEqual(dialog.result, (3, 2))
        self.root.update()

    def test_choice_dialog_returns_value(self):
        dialog = ChoiceDialog(self.root, self.app, "啤酒", "选一个", [("实弹", LIVE), ("空包弹", BLANK)])
        dialog._choose(BLANK)
        self.assertEqual(dialog.result, BLANK)
        self.root.update()

    def test_footer_and_help_show_configured_hotkeys(self):
        footer = self.app.footer_label.cget("text")
        self.assertIn("Ctrl+Alt+Shift+F9 穿透", footer)
        self.assertIn("Ctrl+Alt+Shift+F12 退出", footer)
        esp_label = self.app.hotkey_labels["esp"]
        self.assertIn(f"{esp_label} 透视", footer)
        help_text = self.app._help_text()
        self.assertIn("Ctrl+Alt+Shift+F1 实弹击发", help_text)
        self.assertIn(f"{esp_label} 透视开关", help_text)
        # 按钮文字包含热键提示
        self.assertIn("[Ctrl+Alt+Shift+F1]", self.app._buttons["live"].cget("text"))
        # 未绑定热键的按钮不带方括号
        self.assertNotIn("[", self.app._buttons["new_round"].cget("text"))

    def test_esp_defaults_off_and_notifies_source(self):
        self.assertFalse(self.app.esp_on)
        self.assertFalse(self.source.esp_on)
        self.assertEqual(self.app.esp_button.cget("text"), "透视 关")
        self.assertIn("透视关", self.app.chamber_caption.cget("text"))

    def test_header_fits_default_window_width(self):
        self.root.update_idletasks()
        self.assertLessEqual(self.app.header.winfo_reqwidth(), self.app.width)
        self.assertLessEqual(self.app.footer_label.winfo_reqwidth(), self.app.width)

    def test_esp_toggle_updates_source_and_button(self):
        self.app._dispatch("esp")
        self.root.update()
        self.assertTrue(self.app.esp_on)
        self.assertTrue(self.source.esp_on)
        self.assertEqual(self.app.esp_button.cget("text"), "透视 开")
        self.assertIn("透视开", self.app.chamber_caption.cget("text"))
        self.app._dispatch("esp")
        self.root.update()
        self.assertFalse(self.app.esp_on)
        self.assertFalse(self.source.esp_on)
        self.assertEqual(self.app.esp_button.cget("text"), "透视 关")
        log = self.app.log_text.get("1.0", "end")
        self.assertIn("透视已开启", log)
        self.assertIn("透视已关闭", log)

    def test_esp_off_hides_auto_chamber_but_keeps_counts_and_marks(self):
        state = make_state(
            time.time(),
            seq=9,
            round_id=3,
            initial=(4, 3),
            remaining=(2, 3),
            chamber=(),
            current=None,
            phase="player",
            event=StateEvent(2, "shot", LIVE, None),
        )
        self.session.update_auto(state)
        labels = self._labels()
        self.assertEqual(labels["status"], "已连接")
        self.assertEqual((labels["live"], labels["blank"], labels["total"]), ("2", "3", "5"))
        self.assertEqual(labels["prob"], "40.0%（2/5）")
        view = self.session.snapshot()
        self.assertTrue(all(slot.kind is None and not slot.known for slot in view.slots))
        # 透视关时左键标注仍可用，且驱动概率，不改剩余计数
        self.app._on_chamber_click(SimpleNamespace(x=10, y=10))
        self.root.update()
        self.assertEqual(self._labels()["prob"], "100.0%（已确认实弹）")
        self.assertEqual((self._labels()["live"], self._labels()["blank"]), ("2", "3"))

    def test_esp_on_shows_auto_chamber_and_overlays_marks(self):
        state = make_state(
            time.time(),
            seq=10,
            round_id=3,
            initial=(4, 3),
            remaining=(2, 3),
            chamber=(LIVE, BLANK, BLANK, LIVE, BLANK),
            current=LIVE,
            phase="player",
            event=None,
        )
        self.app._dispatch("esp")
        self.session.update_auto(state)
        labels = self._labels()
        self.assertEqual(labels["prob"], "100.0%（已确认实弹）")
        self.assertEqual([s.kind for s in self.session.snapshot().slots], [LIVE, BLANK, BLANK, LIVE, BLANK])
        # 手动标注叠加在自动弹序上
        self.app._on_chamber_right_click(SimpleNamespace(x=10, y=10))
        self.root.update()
        self.assertEqual(self.session.snapshot().slots[0].kind, BLANK)
        self.assertEqual(self._labels()["prob"], "0.0%（已确认空包弹）")
        self.app._on_chamber_right_click(SimpleNamespace(x=10, y=10))
        self.root.update()
        self.assertEqual(self.session.snapshot().slots[0].kind, LIVE)

    def test_tick_consumes_latest_state_from_source(self):
        self.source.publish(
            make_state(
                time.time(),
                seq=5,
                round_id=2,
                initial=(3, 2),
                remaining=(2, 1),
                chamber=(),
                current=None,
                phase="player",
                event=StateEvent(1, "round_start", None, None),
            )
        )
        self.app._tick()
        self.root.update()
        self.assertTrue(self.session.connected)
        self.assertEqual(self._labels()["status"], "已连接")
        self.assertEqual((self._labels()["live"], self._labels()["blank"]), ("2", "1"))
        self.assertEqual(str(self.app._buttons["live"].cget("state")), tk.DISABLED)

    def test_waiting_status_when_process_found_but_not_located(self):
        self.source.set_status(
            CONNECTION_WAITING, 4242, located=False, message="已连接（等待进入对局）"
        )
        labels = self._labels()
        self.assertEqual(labels["status"], "已连接（等待进入对局）")
        self.assertIn("等待进入对局", labels["hint"])
        self.assertEqual(str(self.app._buttons["new_round"].cget("state")), tk.NORMAL)

    def test_connected_status_when_located_even_without_state(self):
        self.source.set_status(CONNECTION_CONNECTED, 4242, located=True, message="已连接")
        self.assertEqual(self._labels()["status"], "已连接")

    def test_process_disappears_immediately_shows_disconnected(self):
        self.source.publish(
            make_state(time.time(), seq=1, round_id=2, initial=(2, 2), remaining=(1, 2))
        )
        self.app._tick()
        self.root.update()
        self.assertEqual(self._labels()["status"], "已连接")
        # 进程退出（源立即报 disconnected）：不等数据过期迟滞，立刻降级未连接
        self.source.set_status(CONNECTION_DISCONNECTED, None, message="未找到游戏进程")
        self.app._tick()
        self.root.update()
        self.assertFalse(self.session.connected)
        self.assertEqual(self._labels()["status"], "未连接（手动模式）")
        log = self.app.log_text.get("1.0", "end")
        self.assertIn("未连接", log)

    def test_quit_saves_window_state(self):
        self.root.geometry("+123+234")
        self.root.update()
        self.app.log_expanded = False
        self.app._save_state()
        saved = load_config(self.config_path)
        self.assertEqual(saved["window"]["x"], 123)
        self.assertEqual(saved["window"]["y"], 234)
        self.assertFalse(saved["window"]["log_expanded"])
        self.assertFalse(saved["window"]["advanced_expanded"])
        self.assertEqual(saved["window"]["width"], 360)


if __name__ == "__main__":
    unittest.main()
