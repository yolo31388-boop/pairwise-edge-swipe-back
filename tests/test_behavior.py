"""六类缺陷的行为级回归测试。

每个测试类对应题目中的一个故障场景，验证修复机制的可观察行为，
而不仅是入口返回非 None（那由 tests/test_swipeback.py 的契约测试覆盖）。
"""

import pytest

from mobile import swipeback as m
from mobile.swipeback import (
    Point,
    GestureStateMachine,
    build_swipeback,
    load_swipeback,
)


W = m.DEFAULT_CONFIG["screen_width"]


# --------------------------------------------------------------------------- #
# 缺陷 1：侧滑返回与页面内横向滚动冲突（列表横滑到一半被判定返回）
# --------------------------------------------------------------------------- #

class TestDirectionArbitration:
    def test_interior_horizontal_scroll_never_becomes_back(self):
        # 起手点在屏幕中部（列表内），横向左滑再右滑，都属于列表
        trace = [Point(0.0, 120.0, 300.0), Point(0.1, 60.0, 301.0),
                 Point(0.2, 200.0, 300.0)]
        result = m.swb_direction_arbitrate(1, trace=trace)
        assert result.decision == m.SCROLL_H
        assert result.ownership == "scroll"
        assert result.committed is False

    def test_edge_short_drag_cancels_instead_of_exiting(self):
        # 边缘起手但位移不到 1/3：取消返回，页面不退出
        trace = [Point(0.0, 2.0, 300.0), Point(0.1, W * 0.1, 300.0),
                 Point(0.2, W * 0.2, 300.0)]
        result = m.swb_direction_arbitrate(1, trace=trace)
        assert result.decision == m.BACK_CANCEL
        assert result.committed is False

    def test_edge_drag_past_threshold_commits(self):
        trace = [Point(0.0, 2.0, 300.0), Point(0.1, W * 0.5, 300.0),
                 Point(0.2, W * 0.9, 300.0)]
        result = m.swb_direction_arbitrate(1, trace=trace)
        assert result.decision == m.BACK_COMMIT
        assert result.committed is True

    def test_edge_fling_commits_by_velocity(self):
        # 位移只有 20% 屏宽，但 10ms 内完成，速度远超阈值
        trace = [Point(0.0, 2.0, 300.0), Point(0.01, W * 0.2, 300.0)]
        result = m.swb_direction_arbitrate(1, trace=trace)
        assert result.decision == m.BACK_COMMIT
        assert result.reason == "fling-velocity"

    def test_vertical_drag_at_edge_is_scroll(self):
        trace = [Point(0.0, 2.0, 300.0), Point(0.1, 4.0, 200.0),
                 Point(0.2, 3.0, 100.0)]
        result = m.swb_direction_arbitrate(1, trace=trace)
        assert result.decision == m.SCROLL_V

    def test_leftward_edge_drag_is_scroll(self):
        # 边缘起手但全程向左拖且位移超 slop：不是返回方向，归页面滚动
        trace = [Point(0.0, 20.0, 300.0), Point(0.1, 4.0, 300.0)]
        result = m.swb_direction_arbitrate(1, trace=trace)
        assert result.decision == m.SCROLL_H
        # 完整系统里同样不应开启交互式返回事务
        s = build_swipeback()
        s.touch_begin(20.0, 300.0)
        s.touch_move(4.0, 300.0)
        assert s._interaction is None
        end = s.touch_end(4.0, 300.0)
        assert end.decision == m.SCROLL_H
        assert s.nav.stack == ["page-A"]

    def test_axis_locked_for_whole_gesture(self):
        # 先纵向锁定主轴，再大幅横向移动也不能翻案为返回
        s = build_swipeback()
        s.touch_begin(2.0, 300.0)
        s.touch_move(4.0, 220.0)     # 纵向超 slop，锁 v 轴
        assert s.arbiter.axis == "v"
        s.touch_move(W * 0.9, 210.0)  # 之后横向大位移
        assert s.arbiter.axis == "v"
        result = s.touch_end(W * 0.9, 210.0)
        assert result.decision == m.SCROLL_V
        assert s.nav.stack == ["page-A"]

    def test_cancelled_gesture_keeps_list_position(self):
        # 完整系统：边缘短拖取消后，页面栈与列表滚动位置都保持
        s = build_swipeback()
        s.push("page-B")
        offset_before = s.scroll_offset_x
        s.touch_begin(2.0, 300.0)
        s.touch_move(40.0, 300.0)
        s.touch_end(50.0, 300.0)
        s.advance(s.config["rollback_duration"] + 0.05)
        assert s.nav.stack == ["page-A", "page-B"]
        assert s.nav.visible == "page-B"
        assert s.scroll_offset_x == offset_before
        assert s.nav.transitioning is False

    def test_interior_scroll_updates_scroll_offset_not_stack(self):
        s = build_swipeback()
        s.push("page-B")
        s.touch_begin(150.0, 300.0)
        s.touch_move(90.0, 300.0)
        s.touch_end(70.0, 300.0)
        assert s.scroll_offset_x < 0          # 列表向左滚
        assert s.nav.stack == ["page-A", "page-B"]


# --------------------------------------------------------------------------- #
# 缺陷 2：返回动画中再次侧滑，两个页面同时出栈，栈顶与显示不一致
# --------------------------------------------------------------------------- #

class TestSerialPop:
    def test_second_gesture_ignored_during_animation(self):
        s = build_swipeback()
        s.push("page-B")
        s.push("page-C")
        # 第一个边缘手势提交，进入出栈动画
        s.touch_begin(2.0, 300.0)
        s.touch_move(260.0, 300.0)
        s.touch_end(320.0, 300.0)
        assert s.nav.transitioning is True
        # 动画进行中立刻再次侧滑：必须被拒绝
        gen = s.touch_begin(2.0, 300.0)
        s.touch_move(200.0, 300.0)
        second = s.touch_end(320.0, 300.0)
        assert second.decision == m.NONE or s._interaction is None
        assert s.metrics.busy_ignored >= 1
        assert any(e["kind"] == "gesture-busy-ignore" for e in s.log.events())
        s.advance(1.0)
        assert s.nav.stack == ["page-A", "page-B"]
        assert s.nav.visible == s.nav.stack[-1]

    def test_programmatic_pops_serialize_through_queue(self):
        result = m.swb_pop_serial(1)
        # 4 个请求：3 次真实弹出（D/C/B），根页 A 的请求被拒
        assert result.executed == 3
        assert result.root_rejected == 1
        assert result.stack_after == ["page-A"]
        assert result.queued_then_drained >= 1
        # 审计中 begin/complete 严格交替，不存在两个并发 pop-begin
        lifecycle = [k for k in result.serial_order
                     if k in ("pop-begin", "pop-complete")]
        assert lifecycle == ["pop-begin", "pop-complete",
                             "pop-begin", "pop-complete",
                             "pop-begin", "pop-complete"]

    def test_stack_top_always_equals_visible_after_drain(self):
        s = build_swipeback()
        for p in ("B", "C", "D", "E"):
            s.push(f"page-{p}")
        for _ in range(6):
            s.request_back("rapid-tap")
        # 4 个真实弹出动画（每个 0.3s）串行，再留余量让根页拒绝也排空
        s.advance(s.config["animation_duration"] * 5)
        assert s.nav.visible == s.nav.stack[-1]
        assert s.nav.transitioning is False
        assert len(s.nav.queue) == 0

    def test_root_page_pop_is_rejected_safely(self):
        s = build_swipeback()
        s.request_back("at-root")
        s.advance(1.0)
        assert s.nav.stack == ["page-A"]
        assert s.metrics.root_rejects == 1


# --------------------------------------------------------------------------- #
# 缺陷 3：返回时数据已被释放，上一页恢复后白屏
# --------------------------------------------------------------------------- #

class TestDataLifecycle:
    def test_covered_page_data_is_retained(self):
        s = build_swipeback()
        s.push("page-B", {"payload": "B-secret"})
        s.push("page-C", {"payload": "C-secret"})
        assert s.cache.get("page-B") == {"payload": "B-secret"}
        assert "page-B" in s.cache.live

    def test_return_restores_data_no_white_screen(self):
        result = m.swb_data_lifecycle(1)
        assert result.data_present_while_covered is True
        assert result.data_present_on_return is True
        assert result.white_screen is False
        assert result.rollback_keeps_data is True

    def test_data_destroyed_only_after_pop_animation_completes(self):
        s = build_swipeback()
        s.push("page-B", {"payload": "B"})
        s.request_back("button")
        # 动画进行中：page-B 已不在栈上（提交即弹出），但数据还不能销毁
        assert s.cache.has("page-B") is True
        s.advance(s.config["animation_duration"] + 0.05)
        assert s.cache.has("page-B") is False

    def test_rollback_does_not_destroy_any_data(self):
        s = build_swipeback()
        s.push("page-B", {"payload": "B"})
        s.touch_begin(2.0, 300.0)
        s.touch_move(100.0, 300.0)
        s.interrupt()
        s.advance(1.0)
        assert s.cache.has("page-B") is True
        assert s.cache.has("page-A") is True
        assert s.cache.white_screen_events == []

    def test_validation_catches_missing_cache_data(self):
        s = build_swipeback()
        s.push("page-B")
        # 模拟错误实现：提前释放栈内页面数据
        del s.cache._data["page-A"]
        report = s.validate()
        assert report.ok is False
        assert any("missing-cache-data:page-A" in v for v in report.violations)


# --------------------------------------------------------------------------- #
# 缺陷 4：手势被打断后结束回调计数不平，停在中间态
# --------------------------------------------------------------------------- #

class TestStateReset:
    def test_every_begin_has_exactly_one_terminal(self):
        result = m.swb_state_reset(1)
        assert result.final_state == GestureStateMachine.IDLE
        assert result.begins == result.terminals
        assert result.balanced is True
        assert result.pops_match_stack is True

    def test_interrupt_synthesizes_terminal_and_returns_to_idle(self):
        s = build_swipeback()
        s.push("page-B")
        s.touch_begin(2.0, 300.0)
        s.touch_move(120.0, 300.0)
        assert s.gsm.state == GestureStateMachine.CHANGED
        s.interrupt()
        assert s.gsm.state == GestureStateMachine.IDLE
        assert s.gsm.balanced is True
        assert any(e["kind"] == "gesture-cancel" for e in s.log.events())

    def test_stray_terminal_without_begin_is_noop(self):
        s = build_swipeback()
        s.touch_cancel("phantom")   # 没有 begin 的取消
        assert s.gsm.terminals == 0
        assert s.gsm.balanced is True

    def test_force_reset_when_idle_is_idempotent(self):
        s = build_swipeback()
        assert s.gsm.force_reset("probe") == 0
        assert s.gsm.balanced is True

    def test_many_rapid_gestures_remain_balanced(self):
        s = build_swipeback()
        for i in range(5):
            s.push(f"page-{i}-B")
        # 5 个完整提交手势 + 3 个取消 + 2 个打断，全部终态闭环
        for _ in range(5):
            s.touch_begin(2.0, 300.0)
            s.touch_move(260.0, 300.0)
            s.touch_end(320.0, 300.0)
            s.advance(s.config["animation_duration"] + 0.05)
        for _ in range(3):
            s.touch_begin(2.0, 300.0)
            s.touch_move(30.0, 300.0)
            s.touch_end(35.0, 300.0)
            s.advance(s.config["rollback_duration"] + 0.05)
        for _ in range(2):
            s.touch_begin(2.0, 300.0)
            s.touch_move(100.0, 300.0)
            s.interrupt()
            s.advance(s.config["rollback_duration"] + 0.05)
        assert s.gsm.balanced is True
        assert s.gsm.state == GestureStateMachine.IDLE
        assert s.nav.visible == s.nav.stack[-1]
        assert s.validate().ok is True


# --------------------------------------------------------------------------- #
# 缺陷 5：过渡被打断 → 回滚动画
# --------------------------------------------------------------------------- #

class TestInterruptRollback:
    def test_rollback_restores_stack_progress_and_lock(self):
        result = m.swb_interrupt_rollback(1)
        assert result.rolled_back is True
        assert result.stack_unchanged is True
        assert result.lock_released is True
        assert result.data_intact is True
        assert result.progress_end == 0.0

    def test_no_new_gesture_accepted_during_rollback_animation(self):
        s = build_swipeback()
        s.push("page-B")
        s.touch_begin(2.0, 300.0)
        s.touch_move(150.0, 300.0)
        s.interrupt()
        assert s.nav.transitioning is True  # 回滚动画期间仍持锁
        # 新侧滑被串行规则挡住
        s.touch_begin(2.0, 300.0)
        s.touch_move(260.0, 300.0)
        s.touch_end(320.0, 300.0)
        assert s.metrics.busy_ignored >= 1
        assert s.nav.stack == ["page-A", "page-B"]
        s.advance(1.0)
        assert s.nav.transitioning is False

    def test_commit_path_does_not_rollback(self):
        s = build_swipeback()
        s.push("page-B")
        s.touch_begin(2.0, 300.0)
        s.touch_move(260.0, 300.0)
        s.touch_end(320.0, 300.0)
        kinds = [e["kind"] for e in s.log.events()]
        assert "rollback-begin" not in kinds
        s.advance(1.0)
        assert s.nav.stack == ["page-A"]


# --------------------------------------------------------------------------- #
# 缺陷 6：后台恢复后手势状态未重置，一碰屏幕就触发返回
# --------------------------------------------------------------------------- #

class TestForegroundReset:
    def test_foreground_resets_inflight_drag(self):
        result = m.swb_foreground_reset(1)
        assert result.inflight_drag is True
        assert result.synthetic_terminals == 1
        assert result.rolled_back == 1
        assert result.final_state == GestureStateMachine.IDLE
        assert result.fresh_touch_safe is True

    def test_foreground_without_inflight_gesture_is_safe(self):
        s = build_swipeback()
        s.push("page-B")
        s.background()
        reset = s.foreground()
        assert reset == {"synthetic_terminals": 0, "rolled_back": 0}
        assert s.gsm.balanced is True

    def test_touches_while_backgrounded_are_ignored(self):
        s = build_swipeback()
        s.background()
        gen = s.touch_begin(2.0, 300.0)
        assert gen == -1
        assert s.gsm.begins == 0

    def test_first_touch_after_foreground_starts_new_generation(self):
        s = build_swipeback()
        s.push("page-B")
        s.touch_begin(2.0, 300.0)
        s.touch_move(140.0, 300.0)
        gen_dragging = s.gsm.generation
        s.background()
        s.foreground()
        s.advance(1.0)
        gen = s.touch_begin(2.0, 300.0)
        assert gen == gen_dragging + 1
        # 微小移动后抬手：不触发任何出栈
        s.touch_end(6.0, 300.0)
        assert s.nav.stack == ["page-A", "page-B"]
        assert s.metrics.pops == 0

    def test_foreground_reset_emits_audit_event(self):
        s = build_swipeback()
        s.touch_begin(2.0, 300.0)
        s.touch_move(100.0, 300.0)
        s.background()
        s.foreground()
        kinds = [e["kind"] for e in s.log.events()]
        assert "gesture-synthetic-cancel" in kinds
        assert "foreground-reset" in kinds


# --------------------------------------------------------------------------- #
# 流水线入口与全局不变量
# --------------------------------------------------------------------------- #

class TestPipeline:
    def test_load_presets_and_validation(self):
        cfg = load_swipeback(3)
        assert cfg["commit_ratio"] == 0.5
        assert cfg["screen_width"] == m.DEFAULT_CONFIG["screen_width"]
        with pytest.raises(ValueError):
            load_swipeback({"unknown_key": 1})
        with pytest.raises(ValueError):
            load_swipeback({"edge_width": -1.0})
        with pytest.raises(ValueError):
            load_swipeback({"commit_ratio": 2.0})

    def test_render_is_json_serializable(self):
        import json
        snapshot = m.render_swipeback(1)
        json.dumps(snapshot)  # 不抛异常即可
        assert "stack" in snapshot and "gesture" in snapshot

    def test_validate_passes_on_demo_system(self):
        report = m.validate_swipeback(1)
        assert report.ok is True
        assert all(report.checks.values())

    def test_metrics_counts_are_consistent(self):
        metrics = m.metrics_swipeback(1)
        assert metrics["touches_began"] >= metrics["back_commits"]
        assert metrics["queue_depth"] == 0
        assert metrics["pops"] >= 1

    def test_audit_seq_is_contiguous(self):
        events = m.audit_swipeback(1)
        assert [e["seq"] for e in events] == list(range(1, len(events) + 1))

    def test_determinism_across_two_fresh_systems(self):
        report = m.determinism_swipeback(1)
        assert report.equal is True
        assert report.diffs == []

    def test_replay_standard_script_is_valid(self):
        report = m.replay_swipeback()
        assert report.ok is True
        assert len(report.steps) == len(m._canonical_script())
        assert report.final_snapshot["visible"] == report.final_snapshot["stack"][-1]

    def test_replay_accepts_json_script(self):
        import json
        script = json.dumps([
            ["push", ["page-X"], {}],
            ["touch_begin", [2.0, 300.0], {}],
            ["touch_move", [260.0, 300.0], {}],
            ["touch_end", [320.0, 300.0], {}],
        ])
        report = m.replay_swipeback(script)
        assert report.ok is True
        assert report.final_snapshot["stack"] == ["page-A"]

    def test_fallback_at_root_is_noop(self):
        s = build_swipeback()
        report = m.fallback_swipeback(s)
        assert report.available is False
        assert report.action == "noop"

    def test_fallback_on_stack_uses_serial_queue(self):
        s = build_swipeback()
        s.push("page-B")
        report = m.fallback_swipeback(s)
        assert report.available is True
        assert report.action == "enqueue-pop"

    def test_demo_system_full_invariants(self):
        s = m._run_demo_script(build_swipeback())
        report = s.validate()
        assert report.ok is True, report.violations
        assert s.gsm.balanced is True
        assert s.nav.visible == s.nav.stack[-1]
        assert all(pid in s.cache._data for pid in s.nav.stack)
