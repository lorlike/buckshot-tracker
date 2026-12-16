"""纯逻辑测试：状态机（RawSample → ShellState）、透视开关、手动记牌状态机、撤销、概率、事件描述、自动同步。"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from app.memory import (
    BLANK,
    CONNECTION_CONNECTED,
    CONNECTION_DISCONNECTED,
    CONNECTION_WAITING,
    LIVE,
    PHONE_RESULT_TIMEOUT_SECONDS,
    Counts,
    RawSample,
    SampleDebouncer,
    ShellState,
    ShellTracker,
    StateEvent,
    phone_reveal_position,
)
from app.tracker import (
    AutoModeError,
    ManualTracker,
    NeedShellType,
    TrackerError,
    TrackerSession,
    describe_event,
)


class FakeClock:
    """可控时钟：给 TrackerSession / ManualTracker 的 now 用。"""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def sample(
    chamber=("live", "blank"),
    *,
    ap=1000,
    initial=(1, 1),
    current_round=None,
    items=(),
    dealer_holding=False,
    main_loop_finished=True,
    dealer_used_item=False,
    dealer_target="",
    known_shell="",
    dialogue_text=None,
    dialogue_looping=None,
) -> RawSample:
    return RawSample(
        ap=ap,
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


class ShellStateFreshnessTests(unittest.TestCase):
    def test_fresh_within_three_seconds(self):
        state = ShellState(ts=1000.0)
        self.assertTrue(state.is_fresh(now=1000.0))
        self.assertTrue(state.is_fresh(now=1002.9))
        self.assertTrue(state.is_fresh(now=1003.0))

    def test_stale_beyond_three_seconds(self):
        state = ShellState(ts=1000.0)
        self.assertFalse(state.is_fresh(now=1003.01))
        self.assertFalse(state.is_fresh(now=2000.0))

    def test_custom_max_age(self):
        state = ShellState(ts=1000.0)
        self.assertTrue(state.is_fresh(now=1001.0, max_age=2.0))
        self.assertFalse(state.is_fresh(now=1002.5, max_age=2.0))

    def test_missing_ts_is_never_fresh(self):
        self.assertFalse(ShellState().is_fresh(now=0.0))
        self.assertFalse(ShellState(ts=0).is_fresh(now=0.0))


class RoundBasicsTests(unittest.TestCase):
    def test_new_round_state_esp_on(self):
        tracker = ShellTracker()
        state = tracker.update(sample(("live", "live", "blank"), initial=(3, 2)), 100.0, esp_on=True)
        self.assertEqual(state.ts, 100.0)
        self.assertEqual(state.seq, 1)
        self.assertTrue(state.in_game)
        self.assertEqual(state.round_id, 1)
        self.assertEqual(state.initial, Counts(3, 2))
        self.assertEqual(state.remaining, Counts(2, 1))
        self.assertEqual(state.chamber, ("live", "live", "blank"))
        self.assertEqual(state.current, "live")
        self.assertEqual(state.phase, "player")
        self.assertEqual(state.event, StateEvent(1, "round_start", None, None))

    def test_esp_off_hides_chamber_and_current_but_keeps_counts(self):
        tracker = ShellTracker()
        state = tracker.update(sample(("live", "live", "blank"), initial=(3, 2)), 100.0, esp_on=False)
        self.assertEqual(state.chamber, ())
        self.assertIsNone(state.current)
        self.assertEqual(state.remaining, Counts(2, 1))
        self.assertEqual(state.initial, Counts(3, 2))
        self.assertTrue(state.in_game)

    def test_initial_uses_temp_counts_and_falls_back(self):
        tracker = ShellTracker()
        state = tracker.update(sample(("live", "blank"), initial=(3, 4)), 100.0, True)
        self.assertEqual(state.initial, Counts(3, 4))
        tracker2 = ShellTracker()
        state = tracker2.update(sample(("live", "blank"), initial=None), 100.0, True)
        self.assertEqual(state.initial, Counts(1, 1))
        tracker3 = ShellTracker()
        # 非法 temp（比当前弹序还小）时退回当前弹序计数
        state = tracker3.update(sample(("live", "live", "blank"), initial=(1, 1)), 100.0, True)
        self.assertEqual(state.initial, Counts(2, 1))

    def test_idle_when_no_round(self):
        tracker = ShellTracker()
        state = tracker.update(None, 100.0, True)
        self.assertFalse(state.in_game)
        self.assertEqual(state.round_id, 0)
        self.assertEqual(state.initial, Counts(0, 0))
        self.assertEqual(state.remaining, Counts(0, 0))
        self.assertEqual(state.chamber, ())
        self.assertIsNone(state.current)
        self.assertEqual(state.phase, "idle")
        self.assertIsNone(state.event)

    def test_round_end_then_new_round(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank"), initial=(2, 1), ap=100), 100.0, True)
        idle = tracker.update(sample((), initial=(2, 1), ap=100), 101.0, True)
        self.assertFalse(idle.in_game)
        self.assertEqual(idle.chamber, ())
        self.assertIsNone(idle.current)
        self.assertEqual(idle.remaining, Counts(0, 0))
        self.assertEqual(idle.phase, "idle")
        # 不在局内时初始值保持上一轮（与补丁版一致）
        self.assertEqual(idle.initial, Counts(2, 1))
        # 新回合：新 ArrayPrivate
        new_round = tracker.update(sample(("blank", "live", "blank"), initial=(1, 2), ap=200), 102.0, True)
        self.assertEqual(new_round.round_id, 2)
        self.assertEqual(new_round.initial, Counts(1, 2))
        self.assertEqual(new_round.event.type, "round_start")
        self.assertEqual(new_round.event.id, 2)

    def test_new_round_detected_when_ap_changes_mid_game(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank"), initial=(2, 1), ap=100), 100.0, True)
        state = tracker.update(sample(("live", "blank"), initial=(2, 1), ap=200), 101.0, True)
        self.assertEqual(state.round_id, 2)
        self.assertEqual(state.event.type, "round_start")

    def test_seq_and_event_id_are_monotonic(self):
        tracker = ShellTracker()
        p1 = tracker.update(sample(("live", "blank"), ap=100), 100.0, True)
        p2 = tracker.update(sample(("blank",), ap=100), 100.1, True)
        p3 = tracker.update(sample(("blank",), ap=100), 100.2, True)
        self.assertEqual([p1.seq, p2.seq, p3.seq], [1, 2, 3])
        self.assertEqual(p1.event.id, 1)
        self.assertEqual(p2.event.id, 2)
        self.assertEqual(p3.event.id, 2)
        self.assertEqual(p3.event.type, "shot")


class AttachSnapshotTests(unittest.TestCase):
    """需求 2：任何时刻打开记牌器都要直接得到当前完整状态（attach 快照）。"""

    def test_attach_mid_round_uses_current_round_temp_initial_and_remaining(self):
        tracker = ShellTracker()
        # 本轮已装填 3 实 2 空，已打出 2 发，剩 [blank, live]；RoundManager.currentRound = 4
        sample = RawSample(
            ap=777,
            chamber=("blank", "live"),
            initial=(3, 2),
            current_round=4,
            items=(),
            dealer_holding=False,
            main_loop_finished=True,
            dealer_used_item=False,
        )
        state = tracker.update(sample, 100.0, esp_on=True)
        self.assertTrue(state.in_game)
        self.assertEqual(state.round_id, 4)
        self.assertEqual(state.initial, Counts(3, 2))
        self.assertEqual(state.remaining, Counts(1, 1))
        self.assertEqual(state.chamber, ("blank", "live"))
        self.assertEqual(state.current, BLANK)
        self.assertEqual(state.phase, "player")
        self.assertEqual(state.event.type, "round_start")

    def test_attach_mid_round_esp_off_hides_detail_but_counts_correct(self):
        tracker = ShellTracker()
        state = tracker.update(
            RawSample(
                ap=777,
                chamber=("live", "live"),
                initial=(3, 1),
                current_round=2,
                items=(),
            ),
            100.0,
            esp_on=False,
        )
        self.assertTrue(state.in_game)
        self.assertEqual(state.round_id, 2)
        self.assertEqual(state.initial, Counts(3, 1))
        self.assertEqual(state.remaining, Counts(2, 0))
        self.assertEqual(state.chamber, ())
        self.assertIsNone(state.current)

    def test_attach_mid_round_infers_dealer_phase(self):
        tracker = ShellTracker()
        state = tracker.update(
            RawSample(
                ap=777,
                chamber=("live", "blank"),
                initial=(2, 1),
                current_round=3,
                items=(),
                dealer_holding=True,
                main_loop_finished=True,
                dealer_used_item=False,
            ),
            100.0,
            esp_on=True,
        )
        self.assertEqual(state.phase, "dealer")
        self.assertEqual(state.round_id, 3)
        self.assertEqual(state.remaining, Counts(1, 1))

    def test_attach_in_lobby_is_idle_and_empty(self):
        tracker = ShellTracker()
        state = tracker.update(None, 100.0, esp_on=True)
        self.assertFalse(state.in_game)
        self.assertEqual(state.round_id, 0)
        self.assertEqual(state.initial, Counts(0, 0))
        self.assertEqual(state.remaining, Counts(0, 0))
        self.assertEqual(state.chamber, ())
        self.assertIsNone(state.current)
        self.assertEqual(state.phase, "idle")

    def test_attach_during_reload_animation_then_complete(self):
        tracker = ShellTracker()
        # 装填动画中：ShellSpawner 已存在、tempSequence 已完整，但 sequenceArray 尚未填弹
        loading = tracker.update(
            RawSample(ap=50, chamber=(), initial=(2, 2), current_round=2, items=()), 100.0, True
        )
        self.assertFalse(loading.in_game)
        self.assertEqual(loading.remaining, Counts(0, 0))
        self.assertEqual(loading.phase, "idle")
        # 装填完成（哪怕只先放入第一发）：立刻得到本轮初始/剩余/回合号
        started = tracker.update(
            RawSample(ap=50, chamber=("blank",), initial=(2, 2), current_round=2, items=()),
            100.1,
            True,
        )
        self.assertTrue(started.in_game)
        self.assertEqual(started.round_id, 2)
        self.assertEqual(started.initial, Counts(2, 2))
        self.assertEqual(started.remaining, Counts(0, 1))
        self.assertEqual(started.chamber, ("blank",))
        self.assertEqual(started.current, BLANK)
        self.assertEqual(started.event.type, "round_start")

    def test_raw_round_change_starts_new_round_even_with_same_length(self):
        tracker = ShellTracker()
        first = tracker.update(
            sample(("live", "blank"), initial=(2, 1), current_round=3, ap=1), 100.0, True
        )
        self.assertEqual(first.round_id, 3)
        second = tracker.update(
            sample(("blank", "live"), initial=(2, 1), current_round=4, ap=1), 100.1, True
        )
        self.assertEqual(second.round_id, 4)
        self.assertEqual(second.event.type, "round_start")
        self.assertEqual(second.event.id, 2)
        self.assertEqual(second.remaining, Counts(1, 1))

    def test_raw_round_appearing_later_corrects_round_id_without_new_event(self):
        tracker = ShellTracker()
        first = tracker.update(
            RawSample(ap=1, chamber=("live", "blank"), initial=(2, 1), current_round=None, items=()),
            100.0,
            True,
        )
        self.assertEqual(first.round_id, 1)
        second = tracker.update(
            RawSample(ap=1, chamber=("live", "blank"), initial=(2, 1), current_round=5, items=()),
            100.1,
            True,
        )
        self.assertEqual(second.round_id, 5)
        self.assertEqual(second.event.id, first.event.id)
        self.assertEqual(second.initial, Counts(2, 1))

    def test_reset_clears_state_for_fresh_attach(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "live", "blank"), initial=(3, 1), current_round=3, ap=1), 100.0, True)
        tracker.reset()
        state = tracker.update(
            sample(("blank",), initial=(1, 2), current_round=7, ap=2), 100.1, True
        )
        self.assertEqual(state.seq, 1)
        self.assertEqual(state.round_id, 7)
        self.assertEqual(state.initial, Counts(1, 2))
        self.assertEqual(state.remaining, Counts(0, 1))
        self.assertEqual(state.chamber, ("blank",))
        self.assertEqual(state.event.id, 1)
        self.assertEqual(state.event.type, "round_start")

    def test_attach_snapshot_flows_to_session_view(self):
        clock = FakeClock(100.0)
        tracker = ShellTracker()
        state = tracker.update(
            RawSample(
                ap=777,
                chamber=("blank", "live"),
                initial=(3, 2),
                current_round=4,
                items=(),
                dealer_holding=False,
                main_loop_finished=True,
                dealer_used_item=False,
            ),
            clock.now,
            True,
        )
        session = TrackerSession(stale_seconds=3.0, clock=clock)
        self.assertTrue(session.update_auto(state))
        view = session.snapshot()
        self.assertTrue(view.connected)
        self.assertTrue(view.in_game)
        self.assertEqual(view.round_id, 4)
        self.assertEqual((view.initial_live, view.initial_blank), (3, 2))
        self.assertEqual((view.remaining_live, view.remaining_blank), (1, 1))
        self.assertEqual(view.current, BLANK)
        self.assertEqual(view.phase, "player")
        self.assertEqual([s.kind for s in view.slots], [BLANK, LIVE])


class EventTests(unittest.TestCase):
    def test_shot_removal_event(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank", "blank"), initial=(1, 2), ap=1), 100.0, True)
        state = tracker.update(sample(("blank", "blank"), initial=(1, 2), ap=1), 100.1, True)
        self.assertEqual(state.event, StateEvent(2, "shot", "live", None))
        self.assertEqual(state.remaining, Counts(0, 2))
        self.assertEqual(state.chamber, ("blank", "blank"))
        state = tracker.update(sample(("blank",), initial=(1, 2), ap=1), 100.2, True)
        self.assertEqual(state.event.type, "shot")
        self.assertEqual(state.event.value, "blank")

    def test_beer_item_then_removal_is_beer_event(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=()), 100.0, True)
        used = tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=("beer",)), 100.1, True)
        # 使用啤酒本身不产生事件（事件在退弹时产生，与补丁版一致）
        self.assertEqual(used.event.type, "round_start")
        self.assertEqual(used.phase, "item")
        removed = tracker.update(sample(("blank",), initial=(1, 1), ap=1, items=("beer",)), 101.5, True)
        self.assertEqual(removed.event, StateEvent(2, "beer", "live", None))
        # 啤酒事件之后，下一次普通出膛回到 shot
        tracker.update(sample(("live", "blank"), initial=(1, 1), ap=2, items=()), 102.0, True)
        shot = tracker.update(sample(("blank",), initial=(1, 1), ap=2, items=()), 102.1, True)
        self.assertEqual(shot.event.type, "shot")

    def test_dealer_beer_detected_by_dealer_item_phase(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1), 100.0, True)
        # 庄家道具阶段（未持枪、决策未结束、用过道具）退弹 → beer
        state = tracker.update(
            sample(
                ("blank",),
                initial=(1, 1),
                ap=1,
                dealer_holding=False,
                main_loop_finished=False,
                dealer_used_item=True,
            ),
            100.5,
            True,
        )
        self.assertEqual(state.event.type, "beer")
        self.assertEqual(state.event.value, "live")

    def test_dealer_shot_is_shot_not_beer(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1), 100.0, True)
        state = tracker.update(
            sample(
                ("blank",),
                initial=(1, 1),
                ap=1,
                dealer_holding=True,
                main_loop_finished=True,
                dealer_used_item=True,
            ),
            100.5,
            True,
        )
        self.assertEqual(state.event.type, "shot")
        self.assertEqual(state.phase, "dealer")

    def test_inverter_flip_value_respects_esp(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1), 100.0, True)
        state = tracker.update(sample(("blank", "blank"), initial=(1, 1), ap=1), 100.1, True)
        self.assertEqual(state.event, StateEvent(2, "inverter", "blank", None))
        tracker2 = ShellTracker()
        tracker2.update(sample(("live", "blank"), initial=(1, 1), ap=1), 100.0, False)
        state = tracker2.update(sample(("blank", "blank"), initial=(1, 1), ap=1), 100.1, False)
        self.assertEqual(state.event.type, "inverter")
        self.assertIsNone(state.event.value)
        self.assertEqual(state.chamber, ())
        self.assertEqual(state.remaining, Counts(0, 2))

    def test_inverter_item_does_not_emit_until_flip(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=()), 100.0, True)
        used = tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=("inverter",)), 100.1, True)
        self.assertEqual(used.event.type, "round_start")
        self.assertEqual(used.phase, "item")
        flipped = tracker.update(sample(("blank", "blank"), initial=(1, 1), ap=1, items=("inverter",)), 100.2, True)
        self.assertEqual(flipped.event.type, "inverter")

    def test_magnifier_phone_and_generic_item_events(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=()), 100.0, True)
        mag = tracker.update(
            sample(("live", "blank"), initial=(1, 1), ap=1, items=("magnifying glass",)), 100.1, True
        )
        self.assertEqual(mag.event, StateEvent(2, "magnifier", "live", None))
        pending = tracker.update(
            sample(
                ("live", "blank"),
                initial=(1, 1),
                ap=1,
                items=("magnifying glass", "burner phone"),
            ),
            100.2,
            True,
        )
        # 手机：道具出现时先挂起，等 Dialogue.dialogueUI.text 出现揭晓文案
        self.assertEqual(pending.event.id, 2)
        revealed = tracker.update(
            sample(
                ("live", "blank"),
                initial=(1, 1),
                ap=1,
                items=("magnifying glass", "burner phone"),
                dialogue_text="SECOND SHELL ...\n... BLANK.",
                dialogue_looping=True,
            ),
            100.3,
            True,
        )
        self.assertEqual(revealed.event, StateEvent(3, "phone", "blank", 2))
        saw = tracker.update(
            sample(
                ("live", "blank"),
                initial=(1, 1),
                ap=1,
                items=("magnifying glass", "burner phone", "handsaw"),
                dialogue_text="SECOND SHELL ...\n... BLANK.",
                dialogue_looping=False,
            ),
            100.4,
            True,
        )
        self.assertEqual(saw.event, StateEvent(4, "item", None, None))

    def test_items_are_not_replayed_after_turn_reset_or_attach(self):
        tracker = ShellTracker()
        # 中途接入时道具数组已有内容：只同步，不误报事件
        p = tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=("cigarettes",)), 100.0, True)
        self.assertEqual(p.event.type, "round_start")
        # 道具数组清空（BeginPlayerTurn）后再次使用同一道具 → 新事件
        tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=()), 100.5, True)
        p = tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=("cigarettes",)), 100.6, True)
        self.assertEqual(p.event, StateEvent(2, "item", None, None))
        # 数组被重置为不包含旧元素（异常/清空重来）时只重新同步，不误报
        p = tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=("handsaw",)), 100.7, True)
        self.assertEqual(p.event.id, 2)
        # 重新同步后新增元素照常产生事件；beer 在退弹时才产生事件
        p = tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=("handsaw", "beer")), 100.8, True)
        self.assertEqual(p.event.id, 2)
        p = tracker.update(sample(("live", "blank"), initial=(1, 1), ap=1, items=("handsaw", "beer", "inverter")), 100.9, True)
        self.assertEqual(p.event.id, 2)

    def test_shuffle_without_single_flip_does_not_emit_inverter(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "live", "blank"), initial=(2, 1), ap=1), 100.0, True)
        state = tracker.update(sample(("live", "blank", "live"), initial=(2, 1), ap=1), 100.1, True)
        self.assertEqual(state.event.type, "round_start")
        self.assertEqual(state.event.id, 1)


class PhoneRevealTests(unittest.TestCase):
    """需求 3-b/3-c：手机对话文本解析与自动标记；读不到时不乱猜。"""

    def test_parse_phone_prefix_across_game_languages(self):
        cases = {
            "SECOND SHELL ...\n... LIVE ROUND.": 2,
            "SEVENTH SHELL ...\n... BLANK.": 7,
            "第二发子弹 ...\n... 实弹。": 2,
            "第三发子弹\n...  空包弹。": 3,
            "二発目……\n... 実弾。": 2,
            "두 번째 탄 ...\n... 실탄이야.": 2,
            "ВТОРОЙ ПАТРОН ...\n... БОЕВОЙ.": 2,
            "HOW UNFORTUNATE ...": None,
            "I INSERT THE SHELLS\nIN AN UNKNOWN ORDER.": None,
            "": None,
            None: None,
        }
        for text, expected in cases.items():
            self.assertEqual(phone_reveal_position(text), expected, msg=repr(text))

    def test_phone_waits_for_dialogue_text_and_reveals_position_and_kind(self):
        tracker = ShellTracker()
        tracker.update(
            sample(("live", "blank", "live"), initial=(2, 2), ap=1, items=(), dialogue_text="ROUND TEXT"),
            100.0,
            False,
        )
        pending = tracker.update(
            sample(
                ("live", "blank", "live"),
                initial=(2, 2),
                ap=1,
                items=("burner phone",),
                dialogue_text="ROUND TEXT",
            ),
            100.1,
            False,
        )
        self.assertEqual(pending.event.type, "round_start")
        revealed = tracker.update(
            sample(
                ("live", "blank", "live"),
                initial=(2, 2),
                ap=1,
                items=("burner phone",),
                dialogue_text="第三发子弹 ...\n... 实弹。",
                dialogue_looping=True,
            ),
            100.2,
            False,
        )
        self.assertEqual(revealed.event, StateEvent(2, "phone", "live", 3))

    def test_phone_stale_same_text_is_not_treated_as_new_reveal(self):
        stale = "SECOND SHELL ...\n... LIVE ROUND."
        tracker = ShellTracker()
        tracker.update(
            sample(("live", "blank"), initial=(1, 1), ap=1, items=(), dialogue_text=stale),
            100.0,
            True,
        )
        tracker.update(
            sample(
                ("live", "blank"), initial=(1, 1), ap=1, items=("burner phone",), dialogue_text=stale
            ),
            100.1,
            True,
        )
        still = tracker.update(
            sample(
                ("live", "blank"),
                initial=(1, 1),
                ap=1,
                items=("burner phone",),
                dialogue_text=stale,
                dialogue_looping=False,
            ),
            101.0,
            True,
        )
        self.assertEqual(still.event.type, "round_start")
        timed_out = tracker.update(
            sample(
                ("live", "blank"),
                initial=(1, 1),
                ap=1,
                items=("burner phone",),
                dialogue_text=stale,
            ),
            100.1 + PHONE_RESULT_TIMEOUT_SECONDS + 0.1,
            True,
        )
        self.assertEqual(timed_out.event.type, "phone")
        self.assertIsNone(timed_out.event.value)
        self.assertIsNone(timed_out.event.pos)

    def test_phone_same_text_typing_again_is_accepted(self):
        stale = "第三发子弹 ...\n... 实弹。"
        tracker = ShellTracker()
        tracker.update(
            sample(("live", "blank", "blank"), initial=(1, 2), ap=1, items=(), dialogue_text=stale),
            100.0,
            True,
        )
        tracker.update(
            sample(
                ("live", "blank", "blank"),
                initial=(1, 2),
                ap=1,
                items=("burner phone",),
                dialogue_text=stale,
            ),
            100.1,
            True,
        )
        revealed = tracker.update(
            sample(
                ("live", "blank", "blank"),
                initial=(1, 2),
                ap=1,
                items=("burner phone",),
                dialogue_text=stale,
                dialogue_looping=True,
            ),
            100.2,
            True,
        )
        self.assertEqual(revealed.event, StateEvent(2, "phone", "blank", 3))

    def test_phone_out_of_range_or_single_shell_falls_back(self):
        tracker = ShellTracker()
        tracker.update(
            sample(("live", "blank"), initial=(1, 1), ap=1, items=(), dialogue_text="ROUND TEXT"),
            100.0,
            True,
        )
        tracker.update(
            sample(
                ("live", "blank"),
                initial=(1, 1),
                ap=1,
                items=("burner phone",),
                dialogue_text="ROUND TEXT",
            ),
            100.1,
            True,
        )
        # 文案说第 5 发但当前只剩 2 发（旧文本）：忽略
        ignored = tracker.update(
            sample(
                ("live", "blank"),
                initial=(1, 1),
                ap=1,
                items=("burner phone",),
                dialogue_text="第五发子弹 ...\n... 实弹。",
                dialogue_looping=True,
            ),
            100.2,
            True,
        )
        self.assertEqual(ignored.event.type, "round_start")
        # 只剩 1 发时手机只会显示 UNFORTUNATE：直接提示手动标记，不猜
        one = ShellTracker()
        one.update(sample(("live",), initial=(1, 0), ap=2, items=()), 100.0, True)
        state = one.update(
            sample(("live",), initial=(1, 0), ap=2, items=("burner phone",)), 100.1, True
        )
        self.assertEqual(state.event.type, "phone")
        self.assertIsNone(state.event.value)
        self.assertIsNone(state.event.pos)


class PhaseTests(unittest.TestCase):
    def test_phase_from_dealer_flags(self):
        tracker = ShellTracker()
        p = tracker.update(sample(("live", "blank"), ap=1), 100.0, True)
        self.assertEqual(p.phase, "player")
        p = tracker.update(
            sample(("live", "blank"), ap=1, dealer_holding=True, main_loop_finished=True, dealer_used_item=False),
            100.1,
            True,
        )
        self.assertEqual(p.phase, "dealer")
        p = tracker.update(
            sample(("live", "blank"), ap=1, dealer_holding=False, main_loop_finished=False, dealer_used_item=True),
            100.2,
            True,
        )
        self.assertEqual(p.phase, "item")
        p = tracker.update(
            sample(("live", "blank"), ap=1, dealer_holding=False, main_loop_finished=False, dealer_used_item=False),
            100.3,
            True,
        )
        self.assertEqual(p.phase, "player")

    def test_phase_unknown_when_dealer_flags_unavailable(self):
        tracker = ShellTracker()
        p = tracker.update(
            sample(("live", "blank"), ap=1, dealer_holding=None, main_loop_finished=None, dealer_used_item=None),
            100.0,
            True,
        )
        self.assertEqual(p.phase, "unknown")

    def test_player_item_phase_expires(self):
        tracker = ShellTracker()
        tracker.update(sample(("live", "blank"), ap=1, items=()), 100.0, True)
        used = tracker.update(sample(("live", "blank"), ap=1, items=("cigarettes",)), 100.1, True)
        self.assertEqual(used.phase, "item")
        still = tracker.update(sample(("live", "blank"), ap=1, items=("cigarettes",)), 104.0, True)
        self.assertEqual(still.phase, "item")
        done = tracker.update(sample(("live", "blank"), ap=1, items=("cigarettes",)), 106.0, True)
        self.assertEqual(done.phase, "player")

    def test_idle_phase_when_not_in_game(self):
        tracker = ShellTracker()
        state = tracker.update(sample(()), 100.0, True)
        self.assertEqual(state.phase, "idle")


class DebouncerTests(unittest.TestCase):
    def test_requires_two_equal_samples(self):
        debouncer = SampleDebouncer()
        s1 = sample(("live", "blank"), ap=1)
        s2 = sample(("blank",), ap=1)
        self.assertIsNone(debouncer.update(s1))
        self.assertEqual(debouncer.update(s1), s1)
        # 变化第一帧保持旧稳定值，第二帧才接受
        self.assertEqual(debouncer.update(s2), s1)
        self.assertEqual(debouncer.update(s2), s2)
        # 单帧毛刺被过滤
        self.assertEqual(debouncer.update(s1), s2)
        self.assertEqual(debouncer.update(s2), s2)

    def test_none_resets(self):
        debouncer = SampleDebouncer()
        s1 = sample(("live",), ap=1)
        debouncer.update(s1)
        debouncer.update(s1)
        self.assertIsNone(debouncer.update(None))
        self.assertIsNone(debouncer.update(s1))


def esp_off_state(now: float, **overrides) -> ShellState:
    """透视关时采样线程发布的状态：chamber/current 为空，计数等仍为真实值。"""
    data = {
        "ts": now,
        "seq": 20,
        "in_game": True,
        "round_id": 3,
        "initial": Counts(4, 3),
        "remaining": Counts(2, 3),
        "chamber": (),
        "current": None,
        "phase": "player",
        "event": StateEvent(2, "shot", LIVE, None),
    }
    data.update(overrides)
    return ShellState(**data)


def esp_on_state(now: float, **overrides) -> ShellState:
    """透视开时采样线程发布的状态：完整弹序 + current。"""
    data = {
        "chamber": (LIVE, BLANK, BLANK, LIVE, BLANK),
        "current": LIVE,
    }
    data.update(overrides)
    return esp_off_state(now, **data)


class EspDefaultsTests(unittest.TestCase):
    def test_shell_tracker_hides_chamber_when_esp_off(self):
        tracker = ShellTracker()
        sample = RawSample(ap=1, chamber=("live", "blank"), initial=(1, 1))
        off = tracker.update(sample, 100.0, esp_on=False)
        self.assertEqual(off.chamber, ())
        self.assertIsNone(off.current)
        self.assertEqual(off.remaining, Counts(1, 1))
        # 同一采样在透视开时立即给出完整弹序（不产生新事件）
        on = tracker.update(sample, 100.1, esp_on=True)
        self.assertEqual(on.chamber, ("live", "blank"))
        self.assertEqual(on.current, "live")
        self.assertEqual(on.event.id, off.event.id)

    def test_shell_tracker_esp_toggle_back_hides_chamber(self):
        tracker = ShellTracker()
        sample = RawSample(ap=1, chamber=("live", "blank"), initial=(1, 1))
        tracker.update(sample, 100.0, esp_on=True)
        off = tracker.update(sample, 100.1, esp_on=False)
        self.assertEqual(off.chamber, ())
        self.assertIsNone(off.current)
        self.assertEqual(off.remaining, Counts(1, 1))


class EspContractTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(1000.0)
        self.session = TrackerSession(stale_seconds=3.0, clock=self.clock)

    def test_esp_off_auto_state_shows_unknown_slots_and_ratio_probability(self):
        self.session.update_auto(esp_off_state(self.clock.now))
        view = self.session.snapshot()
        self.assertTrue(view.connected)
        self.assertEqual((view.remaining_live, view.remaining_blank), (2, 3))
        self.assertEqual((view.initial_live, view.initial_blank), (4, 3))
        self.assertEqual(view.round_id, 3)
        self.assertEqual(view.phase, "player")
        self.assertEqual(len(view.slots), 5)
        self.assertTrue(all(slot.kind is None and not slot.known for slot in view.slots))
        self.assertIsNone(view.current)
        self.assertAlmostEqual(view.probability, 2 / 5)

    def test_esp_off_manual_marks_still_work_and_drive_probability(self):
        self.session.update_auto(esp_off_state(self.clock.now))
        self.assertEqual(self.session.set_mark(1, LIVE), LIVE)
        self.assertEqual(self.session.set_mark(3, BLANK), BLANK)
        view = self.session.snapshot()
        self.assertEqual(view.current, LIVE)
        self.assertEqual(view.probability, 1.0)
        self.assertEqual(view.slots[0].kind, LIVE)
        self.assertTrue(view.slots[0].known)
        self.assertEqual(view.slots[2].kind, BLANK)
        self.assertTrue(view.slots[2].known)
        self.assertTrue(all(view.slots[i].kind is None for i in (1, 3, 4)))
        self.assertEqual((view.remaining_live, view.remaining_blank), (2, 3))

    def test_esp_off_marks_survive_polls_and_shift_when_shell_fires(self):
        self.session.update_auto(esp_off_state(self.clock.now))
        self.session.set_mark(2, LIVE)
        self.clock.advance(0.1)
        self.session.update_auto(esp_off_state(self.clock.now, seq=21))
        self.assertEqual(self.session.snapshot().slots[1].kind, LIVE)
        # 剩余 5 → 4：原位置 2 的手动标记前移到位置 1
        self.clock.advance(0.1)
        state = esp_off_state(
            self.clock.now,
            seq=22,
            remaining=Counts(1, 3),
            event=StateEvent(3, "shot", LIVE, None),
        )
        self.session.update_auto(state)
        self.assertEqual(self.session.snapshot().slots[0].kind, LIVE)

    def test_esp_on_auto_state_restores_full_chamber(self):
        self.session.update_auto(esp_on_state(self.clock.now))
        view = self.session.snapshot()
        self.assertEqual([s.kind for s in view.slots], [LIVE, BLANK, BLANK, LIVE, BLANK])
        self.assertTrue(all(s.known for s in view.slots))
        self.assertEqual(view.current, LIVE)
        self.assertEqual(view.probability, 1.0)

    def test_toggling_esp_off_hides_chamber_but_keeps_user_marks(self):
        self.session.update_auto(esp_on_state(self.clock.now))
        self.session.set_mark(2, LIVE)  # 叠加在自动弹序上的手动标注
        self.assertEqual(self.session.snapshot().slots[1].kind, LIVE)

        self.clock.advance(0.1)
        self.session.update_auto(esp_off_state(self.clock.now, seq=21))
        view = self.session.snapshot()
        # 自动弹序消失，但手动标注保留在位置 2
        self.assertEqual(view.slots[1].kind, LIVE)
        self.assertTrue(all(view.slots[i].kind is None for i in (0, 2, 3, 4)))
        self.assertEqual((view.remaining_live, view.remaining_blank), (2, 3))

    def test_esp_off_marks_survive_round_end_and_new_round(self):
        self.session.update_auto(esp_off_state(self.clock.now))  # round 3，共 5 发
        self.session.set_mark(2, LIVE)
        self.clock.advance(0.1)
        # 回合结束：in_game=false、剩余 0/0
        self.session.update_auto(
            esp_off_state(
                self.clock.now,
                seq=21,
                in_game=False,
                remaining=Counts(0, 0),
                phase="idle",
                event=None,
            )
        )
        self.assertEqual(self.session.manual.user_marks, {2: LIVE})
        # 下一回合装填：真正的新回合清空上一回合标记并写日志
        self.clock.advance(0.1)
        self.session.update_auto(
            esp_off_state(
                self.clock.now,
                seq=22,
                round_id=4,
                initial=Counts(2, 2),
                remaining=Counts(2, 2),
                event=StateEvent(3, "round_start", None, None),
            )
        )
        view = self.session.snapshot()
        self.assertEqual(view.round_id, 4)
        self.assertEqual(self.session.manual.user_marks, {})
        self.assertEqual([s.kind for s in view.slots], [None, None, None, None])
        self.assertTrue(any("已清除上一回合的标记" in e.text for e in self.session.manual.log))


def _counts(value) -> Counts:
    if isinstance(value, Counts):
        return value
    return Counts(int(value.get("live", 0)), int(value.get("blank", 0)))


def _event(value) -> StateEvent | None:
    if value is None or isinstance(value, StateEvent):
        return value
    return StateEvent(
        id=int(value.get("id", 0)),
        type=str(value.get("type", "unknown")),
        value=value.get("value"),
        pos=value.get("pos"),
    )


def auto_state(now: float, **overrides) -> ShellState:
    """构造一个新鲜的自动状态（默认：初始 4/3，剩余 2/3，位置1=实弹已知）。"""
    data = {
        "ts": now,
        "seq": 10,
        "in_game": True,
        "round_id": 3,
        "initial": {"live": 4, "blank": 3},
        "remaining": {"live": 2, "blank": 3},
        "chamber": [LIVE, None, BLANK, LIVE, BLANK],
        "current": LIVE,
        "phase": "player",
        "event": {"id": 1, "type": "shot", "value": LIVE, "pos": None},
    }
    data.update(overrides)
    return ShellState(
        ts=float(data["ts"]),
        seq=int(data["seq"]),
        in_game=bool(data["in_game"]),
        round_id=int(data["round_id"]),
        initial=_counts(data["initial"]),
        remaining=_counts(data["remaining"]),
        chamber=tuple(data["chamber"]),
        current=data["current"],
        phase=str(data["phase"]),
        event=_event(data["event"]),
    )


class TrackerTestBase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.tracker = ManualTracker(clock=self.clock)

    def logs(self, kind=None):
        return [e.text for e in self.tracker.log if kind is None or e.kind == kind]


# --------------------------------------------------------------------------- 新回合


class NewRoundTests(TrackerTestBase):
    def test_new_round_sets_counts_and_logs(self):
        self.tracker.new_round(4, 3)
        self.assertEqual(self.tracker.initial, Counts(4, 3))
        self.assertEqual(self.tracker.remaining, Counts(4, 3))
        self.assertEqual(self.tracker.total_remaining, 7)
        self.assertEqual(self.tracker.round_id, 1)
        self.assertTrue(self.tracker.in_game)
        self.assertEqual(self.tracker.marks, {})
        self.assertTrue(any("新回合 #1" in line for line in self.logs()))

    def test_round_id_increments_and_marks_cleared_on_new_round(self):
        self.tracker.new_round(2, 2)
        self.tracker.magnifier(LIVE)
        self.tracker.new_round(4, 3)
        self.assertEqual(self.tracker.round_id, 2)
        self.assertEqual(self.tracker.marks, {})
        self.assertEqual(self.tracker.user_marks, {})
        self.assertEqual(self.tracker.remaining, Counts(4, 3))
        self.assertTrue(any("新回合：已清除上一回合的标记" in line for line in self.logs()))

    def test_new_round_clears_out_of_range_marks_with_log(self):
        self.tracker.new_round(2, 4)  # 共 6 发
        self.tracker.phone(2, BLANK)
        self.tracker.phone(5, LIVE)
        self.tracker.new_round(2, 2)  # 共 4 发，位置 5 超出范围
        self.assertEqual(self.tracker.marks, {})
        self.assertEqual(self.tracker.user_marks, {})
        self.assertTrue(
            any("新回合：已清除上一回合的标记" in line for line in self.logs("sync"))
        )

    def test_zero_and_negative_are_rejected(self):
        with self.assertRaises(TrackerError):
            self.tracker.new_round(0, 0)
        with self.assertRaises(TrackerError):
            self.tracker.new_round(-1, 3)
        with self.assertRaises(TrackerError):
            self.tracker.new_round(3, -2)
        self.assertEqual(self.tracker.round_id, 0)

    def test_all_blank_round_is_allowed(self):
        self.tracker.new_round(0, 3)
        self.assertEqual(self.tracker.remaining, Counts(0, 3))
        self.assertEqual(self.tracker.next_probability(), 0.0)


# --------------------------------------------------------------------------- 击发


class FireTests(TrackerTestBase):
    def test_fire_live_decrements_and_removes_current(self):
        self.tracker.new_round(4, 3)
        self.tracker.fire(LIVE)
        self.assertEqual(self.tracker.remaining, Counts(3, 3))
        self.assertEqual(self.tracker.total_remaining, 6)
        self.assertEqual(self.tracker.slots()[0].pos, 1)

    def test_fire_blank_decrements_blank(self):
        self.tracker.new_round(4, 3)
        self.tracker.fire(BLANK)
        self.assertEqual(self.tracker.remaining, Counts(4, 2))

    def test_marks_shift_towards_the_chamber_after_fire(self):
        self.tracker.new_round(3, 3)
        self.tracker.magnifier(LIVE)  # 位置1 = 实弹
        self.tracker.phone(3, BLANK)  # 位置3 = 空包弹
        self.tracker.fire(LIVE)
        self.assertEqual(self.tracker.remaining, Counts(2, 3))
        self.assertEqual(self.tracker.marks, {2: BLANK})  # 原位置3 → 新位置2
        self.assertNotIn(1, self.tracker.marks)

    def test_fire_without_shells_raises(self):
        with self.assertRaises(TrackerError):
            self.tracker.fire(LIVE)
        self.assertFalse(self.tracker.can_undo)

    def test_fire_kind_with_zero_remaining_raises(self):
        self.tracker.new_round(0, 2)
        with self.assertRaises(TrackerError):
            self.tracker.fire(LIVE)
        self.assertEqual(self.tracker.remaining, Counts(0, 2))

    def test_invalid_kind_raises(self):
        self.tracker.new_round(2, 2)
        with self.assertRaises(TrackerError):
            self.tracker.fire("grenade")

    def test_mismatch_with_known_mark_is_logged_as_warning(self):
        self.tracker.new_round(2, 2)
        self.tracker.magnifier(BLANK)
        self.tracker.fire(LIVE)
        self.assertEqual(self.tracker.remaining, Counts(1, 2))
        self.assertTrue(any("不一致" in line for line in self.logs("warn")))

    def test_emptying_the_chamber_ends_the_round(self):
        self.tracker.new_round(1, 0)
        self.tracker.fire(LIVE)
        self.assertEqual(self.tracker.remaining, Counts(0, 0))
        self.assertFalse(self.tracker.in_game)
        self.assertTrue(any("弹匣已空" in line for line in self.logs()))
        with self.assertRaises(TrackerError):
            self.tracker.fire(LIVE)


# --------------------------------------------------------------------------- 啤酒


class BeerTests(TrackerTestBase):
    def test_beer_uses_known_current_mark(self):
        self.tracker.new_round(2, 2)
        self.tracker.magnifier(BLANK)
        self.tracker.beer()
        self.assertEqual(self.tracker.remaining, Counts(2, 1))
        self.assertEqual(self.tracker.marks, {})

    def test_beer_with_unknown_current_asks_user(self):
        self.tracker.new_round(3, 2)
        with self.assertRaises(NeedShellType):
            self.tracker.beer()
        self.assertEqual(self.tracker.remaining, Counts(3, 2))
        self.assertTrue(self.tracker.can_undo)  # 只有新回合这一步在栈里

    def test_beer_with_explicit_type(self):
        self.tracker.new_round(3, 2)
        self.tracker.beer(LIVE)
        self.assertEqual(self.tracker.remaining, Counts(2, 2))

    def test_beer_with_single_shell_is_deterministic(self):
        self.tracker.new_round(1, 0)
        self.tracker.beer()
        self.assertEqual(self.tracker.remaining, Counts(0, 0))
        self.assertFalse(self.tracker.in_game)

    def test_beer_shifts_marks(self):
        self.tracker.new_round(2, 2)
        self.tracker.phone(2, LIVE)
        self.tracker.beer(BLANK)
        self.assertEqual(self.tracker.remaining, Counts(2, 1))
        self.assertEqual(self.tracker.marks, {1: LIVE})

    def test_beer_with_empty_type_raises(self):
        self.tracker.new_round(2, 0)
        with self.assertRaises(TrackerError):
            self.tracker.beer(BLANK)

    def test_beer_on_empty_chamber_raises(self):
        with self.assertRaises(TrackerError):
            self.tracker.beer(LIVE)


# --------------------------------------------------------------------------- 逆变器


class InverterTests(TrackerTestBase):
    def test_inverter_flips_known_current(self):
        self.tracker.new_round(2, 2)
        self.tracker.magnifier(LIVE)
        self.tracker.inverter()
        self.assertEqual(self.tracker.remaining, Counts(1, 3))
        self.assertEqual(self.tracker.marks[1], BLANK)
        self.assertEqual(self.tracker.total_remaining, 4)

    def test_inverter_with_unknown_current_asks_user(self):
        self.tracker.new_round(2, 2)
        with self.assertRaises(NeedShellType):
            self.tracker.inverter()
        self.assertEqual(self.tracker.remaining, Counts(2, 2))

    def test_inverter_with_explicit_current_marks_result(self):
        self.tracker.new_round(2, 2)
        self.tracker.inverter(BLANK)
        self.assertEqual(self.tracker.remaining, Counts(3, 1))
        self.assertEqual(self.tracker.marks[1], LIVE)

    def test_inverter_twice_restores_state(self):
        self.tracker.new_round(2, 2)
        self.tracker.magnifier(LIVE)
        self.tracker.inverter()
        self.tracker.inverter()
        self.assertEqual(self.tracker.remaining, Counts(2, 2))
        self.assertEqual(self.tracker.marks[1], LIVE)

    def test_inverter_with_single_shell_is_deterministic(self):
        self.tracker.new_round(1, 0)
        self.tracker.inverter()
        self.assertEqual(self.tracker.remaining, Counts(0, 1))
        self.assertEqual(self.tracker.marks[1], BLANK)

    def test_inverter_contradiction_raises(self):
        self.tracker.new_round(0, 2)
        with self.assertRaises(TrackerError):
            self.tracker.inverter(LIVE)
        self.assertEqual(self.tracker.remaining, Counts(0, 2))

    def test_inverter_does_not_shift_marks(self):
        self.tracker.new_round(2, 2)
        self.tracker.phone(2, LIVE)
        self.tracker.inverter(BLANK)
        self.assertEqual(self.tracker.marks, {1: LIVE, 2: LIVE})

    def test_inverter_on_empty_chamber_raises(self):
        with self.assertRaises(TrackerError):
            self.tracker.inverter(LIVE)


# --------------------------------------------------------------------------- 放大镜 / 手机


class MagnifierTests(TrackerTestBase):
    def test_magnifier_marks_current_known(self):
        self.tracker.new_round(4, 3)
        self.tracker.magnifier(LIVE)
        slot = self.tracker.slots()[0]
        self.assertEqual((slot.pos, slot.kind, slot.known), (1, LIVE, True))
        self.assertEqual(self.tracker.next_probability(), 1.0)

    def test_magnifier_blank_sets_zero_probability(self):
        self.tracker.new_round(4, 3)
        self.tracker.magnifier(BLANK)
        self.assertEqual(self.tracker.next_probability(), 0.0)

    def test_magnifier_rejects_missing_kind(self):
        self.tracker.new_round(2, 0)
        with self.assertRaises(TrackerError):
            self.tracker.magnifier(BLANK)

    def test_magnifier_can_correct_existing_mark(self):
        self.tracker.new_round(2, 2)
        self.tracker.magnifier(LIVE)
        self.tracker.magnifier(BLANK)
        self.assertEqual(self.tracker.marks[1], BLANK)

    def test_magnifier_on_empty_chamber_raises(self):
        with self.assertRaises(TrackerError):
            self.tracker.magnifier(LIVE)


class PhoneTests(TrackerTestBase):
    def test_phone_marks_position_n(self):
        self.tracker.new_round(4, 3)
        self.tracker.phone(3, LIVE)
        self.assertEqual(self.tracker.marks, {3: LIVE})
        self.assertEqual(self.tracker.slots()[2].kind, LIVE)
        self.assertAlmostEqual(self.tracker.next_probability(), 4 / 7)  # 位置1未知 → 概率仍为比例

    def test_phone_position_one_reveals_current(self):
        self.tracker.new_round(4, 3)
        self.tracker.phone(1, BLANK)
        self.assertEqual(self.tracker.next_probability(), 0.0)
        self.assertEqual(self.tracker.marks[1], BLANK)

    def test_phone_out_of_range_raises(self):
        self.tracker.new_round(2, 2)
        with self.assertRaises(TrackerError):
            self.tracker.phone(0, LIVE)
        with self.assertRaises(TrackerError):
            self.tracker.phone(5, LIVE)
        self.assertEqual(self.tracker.marks, {})

    def test_phone_rejects_missing_kind(self):
        self.tracker.new_round(2, 0)
        with self.assertRaises(TrackerError):
            self.tracker.phone(2, BLANK)

    def test_phone_rejects_non_integer_position(self):
        self.tracker.new_round(2, 2)
        with self.assertRaises(TrackerError):
            self.tracker.phone("abc", LIVE)

    def test_phone_on_empty_chamber_raises(self):
        with self.assertRaises(TrackerError):
            self.tracker.phone(1, LIVE)


# --------------------------------------------------------------------------- 左/右键标记


class SetMarkTests(TrackerTestBase):
    def test_left_click_sets_live_and_toggles_back_to_unknown(self):
        self.tracker.new_round(2, 2)
        self.assertEqual(self.tracker.set_mark(3, LIVE), LIVE)
        self.assertEqual(self.tracker.marks[3], LIVE)
        self.assertIsNone(self.tracker.set_mark(3, LIVE))
        self.assertNotIn(3, self.tracker.marks)

    def test_right_click_sets_blank_and_toggles_back_to_unknown(self):
        self.tracker.new_round(2, 2)
        self.assertEqual(self.tracker.set_mark(2, BLANK), BLANK)
        self.assertEqual(self.tracker.marks[2], BLANK)
        self.assertIsNone(self.tracker.set_mark(2, BLANK))
        self.assertNotIn(2, self.tracker.marks)

    def test_opposite_click_switches_kind(self):
        self.tracker.new_round(2, 2)
        self.tracker.set_mark(1, BLANK)
        self.assertEqual(self.tracker.set_mark(1, LIVE), LIVE)
        self.assertEqual(self.tracker.marks[1], LIVE)
        self.assertEqual(self.tracker.set_mark(1, BLANK), BLANK)
        self.assertEqual(self.tracker.marks[1], BLANK)

    def test_set_mark_does_not_change_remaining_counts(self):
        self.tracker.new_round(1, 1)
        self.tracker.set_mark(1, LIVE)
        self.tracker.set_mark(2, LIVE)  # 允许标注，即使与剩余数量矛盾
        self.assertEqual(self.tracker.remaining, Counts(1, 1))

    def test_mark_contradicting_remaining_produces_warning(self):
        self.tracker.new_round(1, 1)
        self.tracker.set_mark(1, LIVE)
        self.tracker.set_mark(2, LIVE)
        self.assertTrue(any("实弹" in w for w in self.tracker.warnings()))

    def test_known_position_one_drives_probability(self):
        self.tracker.new_round(3, 1)
        self.tracker.set_mark(1, LIVE)
        self.assertEqual(self.tracker.next_probability(), 1.0)
        self.tracker.set_mark(1, BLANK)
        self.assertEqual(self.tracker.next_probability(), 0.0)
        self.tracker.set_mark(1, BLANK)  # 取消后回到比例
        self.assertAlmostEqual(self.tracker.next_probability(), 3 / 4)

    def test_out_of_range_or_empty_chamber_raises(self):
        with self.assertRaises(TrackerError):
            self.tracker.set_mark(1, LIVE)
        self.tracker.new_round(2, 2)
        with self.assertRaises(TrackerError):
            self.tracker.set_mark(9, LIVE)

    def test_invalid_kind_raises(self):
        self.tracker.new_round(2, 2)
        with self.assertRaises(TrackerError):
            self.tracker.set_mark(1, "grenade")

    def test_undo_restores_previous_mark(self):
        self.tracker.new_round(2, 2)
        self.tracker.set_mark(2, LIVE)
        self.tracker.set_mark(2, BLANK)
        self.tracker.undo()
        self.assertEqual(self.tracker.marks, {2: LIVE})
        self.tracker.undo()
        self.assertEqual(self.tracker.marks, {})


# --------------------------------------------------------------------------- 撤销


class UndoTests(TrackerTestBase):
    def test_undo_without_history_raises(self):
        with self.assertRaises(TrackerError):
            self.tracker.undo()

    def test_multi_step_undo(self):
        self.tracker.new_round(3, 3)
        self.tracker.magnifier(LIVE)
        self.tracker.fire(LIVE)
        self.assertEqual(self.tracker.remaining, Counts(2, 3))

        self.tracker.undo()  # 撤销击发
        self.assertEqual(self.tracker.remaining, Counts(3, 3))
        self.assertEqual(self.tracker.marks, {1: LIVE})

        self.tracker.undo()  # 撤销放大镜
        self.assertEqual(self.tracker.marks, {})

        self.tracker.undo()  # 撤销新回合
        self.assertEqual(self.tracker.remaining, Counts(0, 0))
        self.assertEqual(self.tracker.round_id, 0)
        self.assertFalse(self.tracker.in_game)
        self.assertFalse(self.tracker.can_undo)
        with self.assertRaises(TrackerError):
            self.tracker.undo()

    def test_undo_restores_round_id_and_marks_after_phone(self):
        self.tracker.new_round(2, 2)
        self.tracker.phone(4, BLANK)
        self.tracker.undo()
        self.assertEqual(self.tracker.marks, {})
        self.assertEqual(self.tracker.remaining, Counts(2, 2))
        self.assertEqual(self.tracker.round_id, 1)

    def test_failed_action_does_not_push_undo(self):
        self.tracker.new_round(2, 0)
        with self.assertRaises(TrackerError):
            self.tracker.fire(BLANK)
        self.tracker.undo()
        self.assertEqual(self.tracker.round_id, 0)

    def test_undo_beer_and_inverter(self):
        self.tracker.new_round(2, 2)
        self.tracker.beer(BLANK)
        self.tracker.inverter(BLANK)
        self.tracker.undo()
        self.assertEqual(self.tracker.remaining, Counts(2, 1))
        self.tracker.undo()
        self.assertEqual(self.tracker.remaining, Counts(2, 2))
        self.assertEqual(self.tracker.marks, {})


# --------------------------------------------------------------------------- 概率与一致性


class ProbabilityTests(TrackerTestBase):
    def test_ratio_when_current_unknown(self):
        self.tracker.new_round(4, 3)
        self.assertAlmostEqual(self.tracker.next_probability(), 4 / 7)

    def test_zero_when_no_live(self):
        self.tracker.new_round(0, 4)
        self.assertEqual(self.tracker.next_probability(), 0.0)

    def test_one_when_only_live(self):
        self.tracker.new_round(4, 0)
        self.assertEqual(self.tracker.next_probability(), 1.0)

    def test_none_when_chamber_empty(self):
        self.assertIsNone(self.tracker.next_probability())

    def test_known_current_overrides_ratio(self):
        self.tracker.new_round(4, 3)
        self.tracker.magnifier(BLANK)
        self.assertEqual(self.tracker.next_probability(), 0.0)

    def test_probability_follows_fired_shells(self):
        self.tracker.new_round(4, 3)
        self.tracker.fire(LIVE)
        self.assertAlmostEqual(self.tracker.next_probability(), 3 / 6)
        self.tracker.fire(BLANK)
        self.assertAlmostEqual(self.tracker.next_probability(), 3 / 5)

    def test_probability_after_inverter(self):
        self.tracker.new_round(1, 1)
        self.tracker.magnifier(LIVE)
        self.assertEqual(self.tracker.next_probability(), 1.0)
        self.tracker.inverter()
        self.assertEqual(self.tracker.next_probability(), 0.0)
        self.assertEqual(self.tracker.remaining, Counts(0, 2))


class WarningsTests(TrackerTestBase):
    def test_no_warnings_in_consistent_state(self):
        self.tracker.new_round(2, 2)
        self.tracker.magnifier(LIVE)
        self.tracker.phone(2, BLANK)
        self.assertEqual(self.tracker.warnings(), [])

    def test_warning_when_known_marks_exceed_remaining(self):
        self.tracker.new_round(2, 2)
        self.tracker.phone(1, LIVE)
        self.tracker.phone(2, LIVE)
        self.tracker.phone(3, LIVE)
        warnings = self.tracker.warnings()
        self.assertTrue(any("实弹" in w for w in warnings))

    def test_warning_for_blank_marks_exceeding_remaining(self):
        self.tracker.new_round(3, 1)
        self.tracker.phone(1, BLANK)
        self.tracker.phone(2, BLANK)
        self.assertTrue(any("空包弹" in w for w in self.tracker.warnings()))

    def test_warning_for_out_of_range_marks(self):
        self.tracker.new_round(1, 1)
        self.tracker.marks[5] = LIVE
        self.assertTrue(any("超出" in w for w in self.tracker.warnings()))

    def test_warning_when_auto_reports_empty_but_in_game(self):
        state = auto_state(self.clock(), remaining={"live": 0, "blank": 0}, chamber=[], current=None, in_game=True)
        self.tracker.apply_auto(state)
        self.assertTrue(any("弹匣已空" in w for w in self.tracker.warnings()))


# --------------------------------------------------------------------------- 事件描述


class DescribeEventTests(unittest.TestCase):
    """事件播报日志：保留全部事件行，但文案里不出现「自动」字样。"""

    def test_magnifier_and_phone_results_are_described(self):
        self.assertEqual(
            describe_event(StateEvent(5, "magnifier", LIVE, None)),
            "放大镜：第 1 发（当前枪膛）是实弹",
        )
        self.assertEqual(
            describe_event(StateEvent(6, "phone", BLANK, 3)),
            "手机：第 3 发是空包弹",
        )
        self.assertEqual(
            describe_event(StateEvent(7, "phone", LIVE, 2)),
            "手机：第 2 发是实弹",
        )

    def test_phone_without_result_prompts_manual_mark(self):
        self.assertEqual(
            describe_event(StateEvent(1, "phone", None, None)),
            "手机：请手动标记你看到的那一发",
        )
        self.assertEqual(
            describe_event(StateEvent(2, "phone", LIVE, None)),
            "手机：请手动标记你看到的那一发",
        )

    def test_shot_beer_and_generic_events_are_described(self):
        self.assertEqual(describe_event(StateEvent(1, "shot", LIVE, None)), "击发：实弹")
        self.assertEqual(describe_event(StateEvent(2, "shot", BLANK, None)), "击发：空包弹")
        self.assertEqual(describe_event(StateEvent(3, "shot", None, None)), "击发")
        self.assertEqual(describe_event(StateEvent(4, "beer", BLANK, None)), "啤酒：退出一发空包弹")
        self.assertEqual(describe_event(StateEvent(5, "beer", None, None)), "啤酒：退出一发子弹")
        self.assertEqual(describe_event(StateEvent(6, "item", None, None)), "使用道具")
        self.assertEqual(describe_event(StateEvent(7, "reload", None, None)), "重新装填")
        self.assertEqual(describe_event(StateEvent(8, "round_start", None, None)), "新回合开始")
        self.assertEqual(describe_event(StateEvent(9, "mystery", None, None)), "事件 mystery")

    def test_inverter_does_not_reveal_flipped_kind(self):
        self.assertEqual(describe_event(StateEvent(1, "inverter", None, None)), "逆变器：翻转当前枪膛")
        self.assertEqual(describe_event(StateEvent(2, "inverter", LIVE, None)), "逆变器：翻转当前枪膛")

    def test_magnifier_without_value_does_not_reveal_kind(self):
        self.assertEqual(describe_event(StateEvent(1, "magnifier", None, None)), "放大镜：查看当前枪膛")

    def test_no_event_text_contains_auto_wording(self):
        events = (
            StateEvent(1, "shot", LIVE, None),
            StateEvent(2, "beer", BLANK, None),
            StateEvent(3, "inverter", LIVE, None),
            StateEvent(4, "magnifier", LIVE, None),
            StateEvent(5, "phone", BLANK, 3),
            StateEvent(6, "phone", None, None),
            StateEvent(7, "item", None, None),
            StateEvent(8, "reload", None, None),
            StateEvent(9, "round_start", None, None),
            StateEvent(10, "mystery", None, None),
        )
        for event in events:
            self.assertNotIn("自动", describe_event(event), msg=str(event))


# --------------------------------------------------------------------------- 自动同步


class SessionAutoTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(1000.0)
        self.session = TrackerSession(stale_seconds=3.0, clock=self.clock)

    def logs(self, kind=None):
        return [e.text for e in self.session.manual.log if kind is None or e.kind == kind]

    def test_no_state_means_manual_mode(self):
        self.assertFalse(self.session.update_auto(None))
        self.assertFalse(self.session.connected)
        view = self.session.snapshot()
        self.assertFalse(view.connected)
        self.assertEqual(view.phase, "unknown")
        self.assertIsNone(view.probability)
        self.assertEqual(view.total_remaining, 0)

    def test_fresh_state_connects_and_overrides_manual(self):
        self.session.manual.new_round(9, 9)
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now)))
        self.assertTrue(self.session.connected)
        view = self.session.snapshot()
        self.assertEqual((view.remaining_live, view.remaining_blank), (2, 3))
        self.assertEqual((view.initial_live, view.initial_blank), (4, 3))
        self.assertEqual(view.round_id, 3)
        self.assertEqual(view.phase, "player")
        self.assertEqual(view.current, LIVE)
        self.assertEqual(view.probability, 1.0)
        self.assertEqual(view.total_remaining, 5)
        self.assertEqual([s.kind for s in view.slots], [LIVE, None, BLANK, LIVE, BLANK])
        self.assertEqual([s.known for s in view.slots], [True, False, True, True, True])
        self.assertFalse(view.can_undo)  # 自动覆盖后撤销栈清空
        self.assertTrue(any("已连接游戏" in line for line in self.logs("sync")))

    def test_sync_hint_is_shown_then_expires(self):
        self.session.update_auto(auto_state(self.clock.now))
        self.assertEqual(self.session.snapshot().sync_hint, "已同步游戏数据")
        self.clock.advance(2.5)
        state = auto_state(self.clock.now)
        self.session.update_auto(state, now=self.clock.now)
        self.assertIsNotNone(self.session.snapshot().sync_hint)
        self.clock.advance(2.5)
        self.assertIsNone(self.session.snapshot().sync_hint)

    def test_auto_mode_pauses_manual_actions(self):
        self.session.update_auto(auto_state(self.clock.now))
        for call in (
            lambda: self.session.fire(LIVE),
            lambda: self.session.beer(LIVE),
            lambda: self.session.inverter(LIVE),
            lambda: self.session.magnifier(LIVE),
            lambda: self.session.phone(1, LIVE),
            lambda: self.session.undo(),
            lambda: self.session.new_round(2, 2),
        ):
            with self.assertRaises(AutoModeError):
                call()
        self.assertEqual(self.session.snapshot().total_remaining, 5)

    def test_stale_state_falls_back_to_manual_and_keeps_last_counts(self):
        state = auto_state(self.clock.now)
        self.session.update_auto(state)
        # 短暂过期（stale 3s + 迟滞 1.5s 之内）不断开
        self.clock.advance(3.5)
        self.assertTrue(self.session.update_auto(state))
        self.assertTrue(self.session.connected)
        # 超过 stale + 迟滞才降级手动
        self.clock.advance(2.0)
        self.assertFalse(self.session.update_auto(state))
        self.assertFalse(self.session.connected)
        view = self.session.snapshot()
        self.assertFalse(view.connected)
        self.assertEqual(view.phase, "unknown")
        self.assertEqual((view.remaining_live, view.remaining_blank), (2, 3))  # 保留最后一次同步
        self.assertTrue(any("降级为手动模式" in line for line in self.logs("system")))
        # 手动操作恢复可用
        self.session.fire(LIVE)
        self.assertEqual(self.session.snapshot().remaining_live, 1)

    def test_brief_stale_gap_does_not_disconnect_or_flood_logs(self):
        state = auto_state(self.clock.now)
        self.session.update_auto(state)
        # 模拟后台扫描阻塞：3.2s 没有新状态（超过 stale_seconds=3.0 但在迟滞窗口内）
        self.clock.advance(3.2)
        self.assertTrue(self.session.update_auto(None))
        self.assertTrue(self.session.connected)
        self.assertEqual([l for l in self.logs("system") if "降级" in l], [])
        # 扫描完成、新状态到达：保持连接，不重复记“已连接”日志
        self.clock.advance(0.1)
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now, seq=11)))
        self.assertTrue(self.session.connected)
        self.assertEqual(len([l for l in self.logs("sync") if "已连接" in l]), 1)
        self.assertEqual([l for l in self.logs("system") if "降级" in l], [])

    def test_stale_gap_beyond_grace_disconnects_once(self):
        state = auto_state(self.clock.now)
        self.session.update_auto(state)
        self.clock.advance(TrackerSession.DISCONNECT_GRACE_SECONDS + 3.1)
        self.assertFalse(self.session.update_auto(None))
        self.assertFalse(self.session.connected)
        self.assertFalse(self.session.update_auto(None))
        self.assertEqual(len([l for l in self.logs("system") if "降级" in l]), 1)
        # 重新连上只记一次“已连接”
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now, seq=12)))
        self.assertTrue(self.session.connected)
        self.assertEqual(len([l for l in self.logs("sync") if "已连接" in l]), 2)

    def test_disconnect_logged_only_once(self):
        state = auto_state(self.clock.now)
        self.session.update_auto(state)
        self.clock.advance(5.0)
        self.session.update_auto(state)
        self.session.update_auto(state)
        self.session.update_auto(None)
        self.assertEqual(len([l for l in self.logs("system") if "降级" in l]), 1)

    def test_reconnect_after_stale(self):
        state = auto_state(self.clock.now)
        self.session.update_auto(state)
        self.clock.advance(5.0)
        self.session.update_auto(state)
        self.clock.advance(1.0)
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now, seq=11)))
        self.assertTrue(self.session.connected)
        self.assertEqual(len([l for l in self.logs("sync") if "已连接" in l]), 2)

    def test_events_are_logged_once_per_id(self):
        state = auto_state(self.clock.now, event={"id": 5, "type": "magnifier", "value": LIVE, "pos": None})
        self.session.update_auto(state)
        self.session.update_auto(auto_state(self.clock.now, event={"id": 5, "type": "magnifier", "value": LIVE, "pos": None}))
        self.session.update_auto(auto_state(self.clock.now, event={"id": 5, "type": "magnifier", "value": LIVE, "pos": None}))
        magnifiers = [l for l in self.logs("event") if "放大镜" in l]
        self.assertEqual(len(magnifiers), 1)
        self.assertIn("第 1 发（当前枪膛）是实弹", magnifiers[0])

    def test_event_logs_include_broadcasts_without_auto_wording(self):
        self.session.update_auto(auto_state(self.clock.now, event={"id": 5, "type": "shot", "value": LIVE, "pos": None}))
        self.session.update_auto(
            auto_state(self.clock.now, event={"id": 6, "type": "phone", "value": BLANK, "pos": 2})
        )
        self.session.update_auto(auto_state(self.clock.now, event={"id": 7, "type": "beer", "value": BLANK, "pos": None}))
        events = self.logs("event")
        self.assertIn("击发：实弹", events)
        self.assertIn("手机：第 2 发是空包弹", events)
        self.assertIn("啤酒：退出一发空包弹", events)
        self.assertFalse(any("自动" in l for l in self.logs()))

    def test_phone_event_logged_again_after_event_id_restart(self):
        self.session.update_auto(
            auto_state(self.clock.now, event={"id": 5, "type": "phone", "value": BLANK, "pos": 2})
        )
        self.session.update_auto(
            auto_state(self.clock.now, event={"id": 1, "type": "phone", "value": LIVE, "pos": 3})
        )
        phones = [l for l in self.logs("event") if "手机" in l]
        self.assertEqual(len(phones), 2)
        self.assertIn("第 2 发是空包弹", phones[0])
        self.assertIn("第 3 发是实弹", phones[1])

    def test_missing_event_does_not_crash(self):
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now, event=None)))
        self.assertEqual(self.logs("event"), [])

    def test_round_change_is_logged_once_as_new_round(self):
        self.session.update_auto(auto_state(self.clock.now, round_id=3, event=None))
        self.session.update_auto(
            auto_state(
                self.clock.now,
                seq=11,
                round_id=4,
                initial={"live": 2, "blank": 2},
                remaining={"live": 2, "blank": 2},
                chamber=[None, None, None, None],
                current=None,
                event={"id": 2, "type": "round_start", "value": None, "pos": None},
            )
        )
        rounds = [l for l in self.logs("event") if "新回合" in l]
        self.assertEqual(len(rounds), 1)
        self.assertIn("新回合 #4", rounds[0])
        self.assertIn("实弹 2 / 空包弹 2", rounds[0])

    def test_current_field_fills_unknown_chamber_slot(self):
        state = auto_state(
            self.clock.now,
            remaining={"live": 1, "blank": 1},
            chamber=[None, BLANK],
            current=LIVE,
            event=None,
        )
        self.session.update_auto(state)
        view = self.session.snapshot()
        self.assertEqual([s.kind for s in view.slots], [LIVE, BLANK])
        self.assertEqual(view.current, LIVE)
        self.assertEqual(view.probability, 1.0)

    def test_chamber_longer_than_remaining_is_ignored(self):
        state = auto_state(
            self.clock.now,
            remaining={"live": 1, "blank": 0},
            chamber=[LIVE, BLANK, BLANK],
            current=LIVE,
            event=None,
        )
        self.session.update_auto(state)
        view = self.session.snapshot()
        self.assertEqual(view.total_remaining, 1)
        self.assertEqual(len(view.slots), 1)
        self.assertEqual(view.slots[0].kind, LIVE)

    def test_chamber_shorter_than_remaining_leaves_unknowns(self):
        state = auto_state(
            self.clock.now,
            remaining={"live": 2, "blank": 1},
            chamber=[LIVE],
            current=LIVE,
            event=None,
        )
        self.session.update_auto(state)
        view = self.session.snapshot()
        self.assertEqual([s.kind for s in view.slots], [LIVE, None, None])

    def test_auto_age_and_in_game_flags(self):
        self.session.update_auto(auto_state(self.clock.now, in_game=False), now=self.clock.now + 0.5)
        view = self.session.snapshot(now=self.clock.now + 0.5)
        self.assertFalse(view.in_game)
        self.assertAlmostEqual(view.auto_age, 0.5)

    def test_snapshot_log_is_a_copy(self):
        self.session.update_auto(auto_state(self.clock.now, event=None))
        view = self.session.snapshot()
        before = len(view.log)
        self.session.manual.log_note("action", "额外日志")
        self.assertEqual(len(view.log), before)

    def test_manual_mode_full_flow_through_session(self):
        self.session.new_round(4, 3)
        self.session.magnifier(LIVE)
        self.session.fire(LIVE)  # (3,3)，共 6 发
        self.session.phone(1, BLANK)
        self.session.beer()  # 退掉当前空包弹 → (3,2)，共 5 发
        self.session.phone(2, LIVE)
        view = self.session.snapshot()
        self.assertEqual((view.remaining_live, view.remaining_blank), (3, 2))
        self.assertEqual(view.total_remaining, 5)
        self.assertEqual(view.slots[1].kind, LIVE)
        self.assertAlmostEqual(view.probability, 3 / 5)
        self.session.undo()
        undone = self.session.snapshot()
        self.assertIsNone(undone.slots[1].kind)
        self.assertEqual(undone.total_remaining, 5)


# --------------------------------------------------------------------------- 自动模式下的左右键标注


class SessionAutoMarkTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(1000.0)
        self.session = TrackerSession(stale_seconds=3.0, clock=self.clock)

    def logs(self, kind=None):
        return [e.text for e in self.session.manual.log if kind is None or e.kind == kind]

    def test_set_mark_allowed_in_auto_mode_and_keeps_counts(self):
        self.session.update_auto(auto_state(self.clock.now, event=None))
        self.assertEqual(self.session.set_mark(2, LIVE), LIVE)
        view = self.session.snapshot()
        self.assertEqual(view.slots[1].kind, LIVE)
        self.assertTrue(view.slots[1].known)
        self.assertEqual((view.remaining_live, view.remaining_blank), (2, 3))

    def test_auto_annotation_survives_next_poll(self):
        self.session.update_auto(auto_state(self.clock.now, event=None))
        self.session.set_mark(2, LIVE)
        self.clock.advance(0.1)
        self.session.update_auto(auto_state(self.clock.now, event=None))
        self.assertEqual(self.session.snapshot().slots[1].kind, LIVE)

    def test_auto_annotation_toggles_off_restores_auto_mark(self):
        self.session.update_auto(auto_state(self.clock.now, event=None))  # 位置1 自动已知实弹
        self.session.set_mark(1, BLANK)
        self.assertEqual(self.session.snapshot().current, BLANK)
        self.session.set_mark(1, BLANK)
        self.assertEqual(self.session.snapshot().current, LIVE)

    def test_auto_annotation_shifts_when_shell_fires(self):
        self.session.update_auto(auto_state(self.clock.now, event=None))
        self.session.set_mark(3, LIVE)
        state = auto_state(
            self.clock.now,
            remaining={"live": 2, "blank": 2},
            chamber=[None, BLANK, None, BLANK],
            current=None,
            event=None,
        )
        self.session.update_auto(state)
        # 剩余 5 → 4：原位置 3 的手动标注前移到位置 2
        self.assertEqual(self.session.snapshot().slots[1].kind, LIVE)

    def test_auto_annotation_cleared_on_new_round_and_logs(self):
        self.session.update_auto(auto_state(self.clock.now, event=None))  # 共 5 发
        self.session.set_mark(2, LIVE)
        self.session.set_mark(5, BLANK)
        state = auto_state(
            self.clock.now,
            seq=11,
            round_id=4,
            initial={"live": 2, "blank": 1},
            remaining={"live": 2, "blank": 1},
            chamber=[None, None, None],
            current=None,
            event={"id": 2, "type": "round_start", "value": None, "pos": None},
        )
        self.session.update_auto(state)
        self.assertEqual(self.session.manual.user_marks, {})
        self.assertEqual([s.kind for s in self.session.snapshot().slots], [None, None, None])
        self.assertTrue(
            any("新回合：已清除上一回合的标记" in line for line in self.logs("sync"))
        )

    def test_auto_annotation_survives_round_end_gap_then_cleared_on_new_round(self):
        self.session.update_auto(auto_state(self.clock.now, event=None))  # round 3，共 5 发
        self.session.set_mark(2, LIVE)
        self.session.set_mark(4, BLANK)
        # 回合结束（还有剩余子弹时结束）：in_game=false、剩余 0/0、事件不变
        self.session.update_auto(
            auto_state(
                self.clock.now,
                seq=11,
                in_game=False,
                remaining={"live": 0, "blank": 0},
                chamber=[],
                current=None,
                phase="idle",
                event=None,
            )
        )
        self.assertEqual(self.session.manual.user_marks, {2: LIVE, 4: BLANK})
        self.assertEqual(self.session.snapshot().slots, [])
        # 装填动画期间反复轮询也不丢标记
        self.clock.advance(0.1)
        self.session.update_auto(
            auto_state(
                self.clock.now,
                seq=12,
                in_game=False,
                remaining={"live": 0, "blank": 0},
                chamber=[],
                current=None,
                phase="idle",
                event=None,
            )
        )
        self.assertEqual(self.session.manual.user_marks, {2: LIVE, 4: BLANK})
        # 下一回合装填完成：真正的新回合清空上一回合全部标记
        self.clock.advance(0.1)
        self.session.update_auto(
            auto_state(
                self.clock.now,
                seq=13,
                round_id=4,
                initial={"live": 2, "blank": 3},
                remaining={"live": 2, "blank": 3},
                chamber=[None, None, None, None, None],
                current=None,
                event={"id": 2, "type": "round_start", "value": None, "pos": None},
            )
        )
        self.assertEqual(self.session.manual.user_marks, {})
        slots = self.session.snapshot().slots
        self.assertTrue(all(slot.kind is None for slot in slots))
        self.assertTrue(any("已清除上一回合的标记" in line for line in self.logs("sync")))

    def test_auto_magnifier_marks_position_one_and_logs(self):
        state = auto_state(
            self.clock.now,
            remaining={"live": 2, "blank": 3},
            chamber=[],
            current=None,
            event={"id": 2, "type": "magnifier", "value": BLANK, "pos": None},
        )
        self.session.update_auto(state)
        self.assertEqual(self.session.manual.user_marks, {1: BLANK})
        view = self.session.snapshot()
        self.assertEqual(view.current, BLANK)
        self.assertEqual(view.probability, 0.0)
        self.assertTrue(
            any("放大镜：第 1 发（当前枪膛）是空包弹" in l for l in self.logs("event"))
        )

    def test_auto_phone_reveal_marks_position_and_logs(self):
        state = auto_state(
            self.clock.now,
            remaining={"live": 2, "blank": 3},
            chamber=[],
            current=None,
            event={"id": 2, "type": "phone", "value": LIVE, "pos": 3},
        )
        self.session.update_auto(state)
        self.assertEqual(self.session.manual.user_marks, {3: LIVE})
        self.assertEqual(self.session.snapshot().slots[2].kind, LIVE)
        self.assertTrue(any("手机：第 3 发是实弹" in l for l in self.logs("event")))

    def test_auto_magnifier_mark_flips_after_inverter(self):
        self.session.update_auto(
            auto_state(
                self.clock.now,
                remaining={"live": 2, "blank": 3},
                chamber=[],
                current=None,
                event={"id": 2, "type": "magnifier", "value": LIVE, "pos": None},
            )
        )
        self.assertEqual(self.session.manual.user_marks, {1: LIVE})
        self.session.update_auto(
            auto_state(
                self.clock.now,
                seq=11,
                remaining={"live": 1, "blank": 4},
                chamber=[],
                current=None,
                event={"id": 3, "type": "inverter", "value": None, "pos": None},
            )
        )
        self.assertEqual(self.session.manual.user_marks, {1: BLANK})
        self.assertEqual(self.session.snapshot().probability, 0.0)

    def test_auto_phone_without_result_prompts_manual_mark_without_guessing(self):
        state = auto_state(
            self.clock.now,
            remaining={"live": 2, "blank": 3},
            chamber=[],
            current=None,
            event={"id": 2, "type": "phone", "value": None, "pos": None},
        )
        self.session.update_auto(state)
        self.assertEqual(self.session.manual.user_marks, {})
        self.assertTrue(any("手机：请手动标记你看到的那一发" in l for l in self.logs("event")))

    def test_auto_mark_not_reapplied_for_same_event_after_user_unmarks(self):
        state = auto_state(
            self.clock.now,
            event={"id": 2, "type": "phone", "value": LIVE, "pos": 3},
        )
        self.session.update_auto(state)
        self.assertEqual(self.session.manual.user_marks.get(3), LIVE)
        self.assertEqual(self.session.set_mark(3, LIVE), None)  # 再点一次取消
        self.session.update_auto(
            auto_state(self.clock.now, event={"id": 2, "type": "phone", "value": LIVE, "pos": 3})
        )
        self.assertNotIn(3, self.session.manual.user_marks)

    def test_first_attach_into_different_round_keeps_existing_marks(self):
        self.session.manual.new_round(2, 2)
        self.session.manual.set_mark(2, LIVE)
        self.session.update_auto(
            auto_state(self.clock.now, seq=1, round_id=7, event=None)
        )
        self.assertEqual(self.session.manual.user_marks, {2: LIVE})
        self.assertFalse(any("已清除上一回合的标记" in line for line in self.logs()))

    def test_seq_reset_reattach_with_different_round_keeps_marks(self):
        self.session.update_auto(auto_state(self.clock.now, seq=100, event=None))
        self.session.set_mark(2, LIVE)
        self.session.update_auto(
            auto_state(
                self.clock.now,
                seq=1,
                round_id=9,
                initial={"live": 1, "blank": 3},
                remaining={"live": 1, "blank": 3},
                chamber=[None, None, None, None],
                current=None,
                event={"id": 1, "type": "round_start", "value": None, "pos": None},
            )
        )
        self.assertEqual(self.session.manual.user_marks, {2: LIVE})
        self.assertFalse(any("已清除上一回合的标记" in line for line in self.logs()))

    def test_round_id_correction_without_round_start_event_keeps_marks(self):
        self.session.update_auto(auto_state(self.clock.now, seq=10, round_id=1, event=None))
        self.session.set_mark(2, LIVE)
        self.session.update_auto(auto_state(self.clock.now, seq=11, round_id=5, event=None))
        self.assertEqual(self.session.manual.user_marks, {2: LIVE})
        self.assertFalse(any("已清除上一回合的标记" in line for line in self.logs()))

    def test_last_shell_consumed_removes_position_one_annotation(self):
        self.session.update_auto(
            auto_state(
                self.clock.now,
                round_id=3,
                initial={"live": 1, "blank": 0},
                remaining={"live": 1, "blank": 0},
                chamber=[None],
                current=None,
                event=None,
            )
        )
        self.session.set_mark(1, LIVE)
        self.session.update_auto(
            auto_state(
                self.clock.now,
                seq=11,
                round_id=3,
                in_game=False,
                remaining={"live": 0, "blank": 0},
                chamber=[],
                current=None,
                phase="idle",
                event={"id": 2, "type": "shot", "value": LIVE, "pos": None},
            )
        )
        self.assertEqual(self.session.manual.user_marks, {})
        self.session.update_auto(
            auto_state(
                self.clock.now,
                seq=12,
                round_id=4,
                initial={"live": 1, "blank": 1},
                remaining={"live": 1, "blank": 1},
                chamber=[None, None],
                current=None,
                event={"id": 3, "type": "round_start", "value": None, "pos": None},
            )
        )
        self.assertIsNone(self.session.snapshot().slots[0].kind)

    def test_reconnect_keeps_annotations_made_before_and_during_disconnect(self):
        state = auto_state(self.clock.now, event=None)
        self.session.update_auto(state)
        self.session.set_mark(2, LIVE)
        self.clock.advance(5.0)
        self.session.update_auto(state)  # 过期 → 断开
        self.assertFalse(self.session.connected)
        self.assertEqual(self.session.manual.user_marks, {2: LIVE})
        self.session.set_mark(4, BLANK)  # 断开期间手动补标
        self.clock.advance(0.1)
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now, seq=11, event=None)))
        self.assertEqual(self.session.manual.user_marks, {2: LIVE, 4: BLANK})
        slots = self.session.snapshot().slots
        self.assertEqual(slots[1].kind, LIVE)
        self.assertEqual(slots[3].kind, BLANK)

    def test_reconnect_shifts_annotations_for_shells_removed_while_disconnected(self):
        state = auto_state(self.clock.now, event=None)  # 共 5 发
        self.session.update_auto(state)
        self.session.set_mark(3, LIVE)
        self.clock.advance(5.0)
        self.session.update_auto(state)  # 断开
        self.clock.advance(0.1)
        self.assertTrue(
            self.session.update_auto(
                auto_state(
                    self.clock.now,
                    seq=11,
                    remaining={"live": 1, "blank": 3},
                    chamber=[None, BLANK, None, BLANK],
                    current=None,
                    event=None,
                )
            )
        )
        self.assertEqual(self.session.manual.user_marks, {2: LIVE})

    def test_seq_reset_treats_state_as_new_session_without_shifting(self):
        self.session.update_auto(auto_state(self.clock.now, seq=100, event=None))  # 共 5 发
        self.session.set_mark(2, LIVE)
        # 游戏重启：seq 回退，round_id 恰好相同但总弹数更少
        self.session.update_auto(
            auto_state(
                self.clock.now,
                seq=1,
                round_id=3,
                initial={"live": 1, "blank": 1},
                remaining={"live": 1, "blank": 1},
                chamber=[None, None],
                current=None,
                event=None,
            )
        )
        self.assertEqual(self.session.manual.user_marks, {2: LIVE})

    def test_disconnect_keeps_last_marks_and_restores_manual_undo(self):
        state = auto_state(self.clock.now, event=None)
        self.session.update_auto(state)
        self.session.set_mark(2, BLANK)
        self.clock.advance(5.0)
        self.session.update_auto(state)
        view = self.session.snapshot()
        self.assertFalse(view.connected)
        self.assertEqual(view.slots[1].kind, BLANK)
        self.session.set_mark(2, LIVE)
        self.assertEqual(self.session.manual.marks.get(2), LIVE)
        self.session.undo()
        self.assertEqual(self.session.manual.marks.get(2), BLANK)

    def test_other_manual_actions_still_paused_in_auto_mode(self):
        self.session.update_auto(auto_state(self.clock.now, event=None))
        with self.assertRaises(AutoModeError):
            self.session.fire(LIVE)
        with self.assertRaises(AutoModeError):
            self.session.undo()
        with self.assertRaises(AutoModeError):
            self.session.new_round(2, 2)


class AutoMarkFlowTests(unittest.TestCase):
    """需求 3-c：ShellTracker → TrackerSession 完整链路：日志 + 自动标记。"""

    def setUp(self):
        self.clock = FakeClock(1000.0)
        self.session = TrackerSession(stale_seconds=5.0, clock=self.clock)
        self.tracker = ShellTracker()

    def feed(self, **kwargs):
        base = {
            "ap": 1,
            "chamber": (LIVE, BLANK, LIVE),
            "initial": (2, 2),
            "items": (),
            "dealer_holding": False,
            "main_loop_finished": True,
            "dealer_used_item": False,
        }
        base.update(kwargs)
        sample = RawSample(**base)
        state = self.tracker.update(sample, self.clock.now, esp_on=False)
        self.session.update_auto(state)
        return state

    def logs(self, kind=None):
        return [e.text for e in self.session.manual.log if kind is None or e.kind == kind]

    def test_magnifier_marks_position_one_even_with_esp_off(self):
        self.feed(dialogue_text="ROUND TEXT")
        self.clock.advance(0.1)
        self.feed(items=("magnifying glass",), dialogue_text="ROUND TEXT")
        view = self.session.snapshot()
        self.assertEqual(self.session.manual.user_marks, {1: LIVE})
        self.assertEqual(view.slots[0].kind, LIVE)
        self.assertEqual(view.probability, 1.0)
        self.assertTrue(any("放大镜：第 1 发（当前枪膛）是实弹" in l for l in self.logs("event")))

    def test_phone_dialogue_marks_position_and_logs_end_to_end(self):
        self.feed(dialogue_text="ROUND TEXT")
        self.clock.advance(0.1)
        self.feed(items=("burner phone",), dialogue_text="ROUND TEXT")
        self.clock.advance(0.1)
        self.feed(
            items=("burner phone",),
            dialogue_text="第三发子弹 ...\n... 实弹。",
            dialogue_looping=True,
        )
        view = self.session.snapshot()
        self.assertEqual(self.session.manual.user_marks, {3: LIVE})
        self.assertEqual(view.slots[2].kind, LIVE)
        self.assertTrue(any("手机：第 3 发是实弹" in l for l in self.logs("event")))
        # 日志里不出现「自动」字样
        self.assertFalse(any("自动" in l for l in self.logs()))


class SessionConnectionTests(unittest.TestCase):
    """需求 1：连接阶段状态机、变化日志（不刷屏）、进程退出立即降级。"""

    def setUp(self):
        self.clock = FakeClock(1000.0)
        self.session = TrackerSession(stale_seconds=3.0, clock=self.clock)

    def logs(self, kind=None):
        return [e.text for e in self.session.manual.log if kind is None or e.kind == kind]

    def test_initial_disconnected_silent_and_waiting_logs_once(self):
        self.session.update_connection(CONNECTION_DISCONNECTED)
        self.assertEqual(self.logs(), [])
        self.session.update_connection(CONNECTION_WAITING, 1234)
        self.session.update_connection(CONNECTION_WAITING, 1234)
        for _ in range(5):
            self.session.update_connection(CONNECTION_WAITING, 1234)
        waiting = [l for l in self.logs() if "等待进入对局" in l]
        self.assertEqual(len(waiting), 1)
        self.assertIn("1234", waiting[0])

    def test_waiting_to_connected_logs_once_when_data_arrives(self):
        self.session.update_connection(CONNECTION_DISCONNECTED)
        self.session.update_connection(CONNECTION_WAITING, 1234)
        self.session.update_connection(CONNECTION_CONNECTED, 1234)
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now)))
        self.assertTrue(self.session.connected)
        self.clock.advance(0.1)
        self.session.update_connection(CONNECTION_CONNECTED, 1234)
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now, seq=11)))
        connected = [l for l in self.logs("sync") if l.startswith("已连接游戏")]
        self.assertEqual(len(connected), 1)

    def test_lost_then_restored_location_logs_once(self):
        self.session.update_connection(CONNECTION_WAITING, 1234)
        self.session.update_connection(CONNECTION_CONNECTED, 1234)
        self.session.update_auto(auto_state(self.clock.now))
        self.clock.advance(0.1)
        self.session.update_connection(CONNECTION_WAITING, 1234)
        self.session.update_connection(CONNECTION_WAITING, 1234)
        self.assertEqual(len([l for l in self.logs() if "定位失效" in l]), 1)
        self.session.update_connection(CONNECTION_CONNECTED, 1234)
        self.session.update_connection(CONNECTION_CONNECTED, 1234)
        self.assertEqual(len([l for l in self.logs() if "已定位 ShellSpawner" in l]), 1)

    def test_process_exit_disconnects_immediately_and_ignores_old_fresh_state(self):
        self.session.update_connection(CONNECTION_CONNECTED, 1234)
        state = auto_state(self.clock.now)
        self.assertTrue(self.session.update_auto(state))
        self.assertTrue(self.session.connected)
        self.session.update_connection(CONNECTION_DISCONNECTED, None)
        self.assertFalse(self.session.connected)
        self.assertTrue(any("未连接" in l for l in self.logs("system")))
        # 旧状态仍在 3 秒新鲜期内，但进程已退出：不得自动重新连上
        self.assertFalse(self.session.update_auto(state))
        self.assertFalse(self.session.connected)
        self.session.update_connection(CONNECTION_DISCONNECTED, None)
        self.assertFalse(self.session.update_auto(None))
        disconnect_logs = [l for l in self.logs("system") if "未连接" in l or "降级" in l]
        self.assertEqual(len(disconnect_logs), 1)

    def test_process_restart_pid_change_logs_and_reconnects(self):
        self.session.update_connection(CONNECTION_CONNECTED, 111)
        self.session.update_auto(auto_state(self.clock.now))
        self.clock.advance(0.1)
        self.session.update_connection(CONNECTION_CONNECTED, 222)
        self.session.update_connection(CONNECTION_CONNECTED, 222)
        changed = [l for l in self.logs("sync") if "游戏进程已更换" in l]
        self.assertEqual(len(changed), 1)
        self.assertIn("111", changed[0])
        self.assertIn("222", changed[0])
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now, seq=1, round_id=5)))
        self.assertEqual(self.session.snapshot().round_id, 5)

    def test_reconnect_after_exit_logs_waiting_and_connected_once(self):
        self.session.update_connection(CONNECTION_CONNECTED, 111)
        self.session.update_auto(auto_state(self.clock.now))
        self.session.update_connection(CONNECTION_DISCONNECTED, None)
        self.clock.advance(0.1)
        self.session.update_connection(CONNECTION_WAITING, 222)
        self.session.update_connection(CONNECTION_WAITING, 222)
        self.assertEqual(len([l for l in self.logs() if "等待进入对局" in l]), 1)
        self.session.update_connection(CONNECTION_CONNECTED, 222)
        self.assertTrue(self.session.update_auto(auto_state(self.clock.now, seq=1, round_id=2)))
        self.assertTrue(self.session.connected)


class UserFacingWordingTests(unittest.TestCase):
    """用户可见文案（app/ 下非文档字符串的字符串字面量）不出现「自动」字样。"""

    def test_app_user_facing_strings_have_no_auto_wording(self):
        app_dir = Path(__file__).resolve().parent.parent / "app"
        offenders = []
        for path in sorted(app_dir.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            docstrings = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    body = getattr(node, "body", [])
                    first = body[0] if body else None
                    if (
                        isinstance(first, ast.Expr)
                        and isinstance(first.value, ast.Constant)
                        and isinstance(first.value.value, str)
                    ):
                        docstrings.add(id(first.value))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                    continue
                if id(node) in docstrings:
                    continue
                if "自动" in node.value:
                    offenders.append(f"{path.name}:{node.lineno}: {node.value!r}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
