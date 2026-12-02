"""侧滑返回与页面栈：六类冲突的修复实现。

修复对照（题目六类缺陷 → 本模块机制）：

1. 手势与页面内横向滚动冲突
   → :class:`GestureArbiter` 按「边缘门禁 + 轴向锁定 + 提交阈值/速度」仲裁，
   非边缘起手的横向移动永远归页面滚动，边缘短拖不跨阈值只取消不退出。
2. 返回动画中再次侧滑导致两个页面同时出栈
   → :class:`NavigationController` 的 FIFO 串行队列 + 过渡锁，
   动画未完成时新的弹出请求只能排队、新手势被拒绝，栈顶始终等于可见页。
3. 返回后上一页数据已释放导致白屏
   → :class:`LifecycleCache` 把数据存活期绑定到页面栈存活期，
   页面被覆盖只发 disappear 不释放，只有真正出栈完成才 destroy。
4. 手势被打断后结束回调计数不平、停在中间态
   → :class:`GestureStateMachine` 以代（generation）为单位，
   每次 begin 必须且只能配对一个终态回调（end/cancel/force_reset），终态即复位 idle。
5. 过渡被打断
   → 交互式拖动只在提交时才改栈；打断走回滚动画，结束后解锁、栈与数据原样保留。
6. 后台恢复后手势状态残留
   → :meth:`SwipeBackSystem.foreground` 强制回收未决手势（合成终态）并回滚半成品过渡，
   恢复后第一笔触摸是全新一代，不可能误触返回。

模块只依赖标准库；时钟与定时器均可注入，保证确定性与可重放。
"""

from __future__ import annotations

import json
import math
import os
from collections import deque
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

__all__ = [
    # 六个核心机制入口
    "swb_direction_arbitrate",
    "swb_pop_serial",
    "swb_data_lifecycle",
    "swb_state_reset",
    "swb_interrupt_rollback",
    "swb_foreground_reset",
    # 九个流水线入口
    "load_swipeback",
    "build_swipeback",
    "render_swipeback",
    "validate_swipeback",
    "metrics_swipeback",
    "audit_swipeback",
    "fallback_swipeback",
    "determinism_swipeback",
    "replay_swipeback",
    # 主要领域对象
    "SwipeBackSystem",
    "GestureArbiter",
    "GestureStateMachine",
    "NavigationController",
    "LifecycleCache",
]


# --------------------------------------------------------------------------- #
# 常量与默认配置
# --------------------------------------------------------------------------- #

DEFAULT_CONFIG: Dict[str, Any] = {
    "screen_width": 375.0,
    "screen_height": 667.0,
    "edge_width": 24.0,        # 左缘热区宽度
    "touch_slop": 8.0,         # 轴向锁定的最小位移
    "commit_ratio": 1.0 / 3.0, # 横向位移超过屏宽 1/3 才提交返回
    "fling_velocity": 800.0,   # 或末段速度超过该阈值（px/s）也可提交
    "animation_duration": 0.3, # 出栈动画时长
    "rollback_duration": 0.25, # 回滚动画时长
    "edge_gesture_enabled": True,
    "cache_survivors": 2,      # 已销毁页面数据的幸存者缓存容量
}

# 仲裁结论标签
BACK_COMMIT = "back-commit"   # 边缘右滑且跨阈值：提交返回
BACK_CANCEL = "back-cancel"   # 边缘右拖但未跨阈值：取消，页面保留
SCROLL_H = "scroll-h"         # 横向归页面滚动（含非边缘起手）
SCROLL_V = "scroll-v"         # 纵向滚动
NONE = "none"                 # 位移不足，无归属

BACK_OWNERSHIP = (BACK_COMMIT, BACK_CANCEL)

APP_ACTIVE = "active"
APP_BACKGROUND = "background"


# --------------------------------------------------------------------------- #
# 基础设施：确定性时钟、定时器、审计日志
# --------------------------------------------------------------------------- #

class Clock:
    """可注入的确定性时钟，只随 :meth:`advance` 前进。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = float(start)

    def now(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += float(dt)


class Scheduler:
    """单线程定时任务表；过渡动画的完成/回滚完成都通过它串行驱动。"""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self._timers: List[list] = []
        self._seq = 0

    def after(self, delay: float, fn: Callable[[], None], *, token: Any = None) -> int:
        # 到期时间以「调用时刻」的时钟为基准；串行链上后入队的定时器，
        # 其动画时长从它真正开始的时刻重新计算，不会被前一个动画吞掉。
        self._seq += 1
        timer_id = self._seq
        self._timers.append([self.clock.now() + delay, timer_id, fn, token])
        return timer_id

    def cancel_by_token(self, token: Any) -> int:
        before = len(self._timers)
        self._timers = [x for x in self._timers if x[3] != token]
        return before - len(self._timers)

    def run_due(self) -> bool:
        # 回调（如 _finish_commit → _pump）可能在同一时钟下重新入队新任务，
        # 故每次触发后基于最新 _timers 重新扫描，杜绝大跨度推进时的任务饿死。
        ran = False
        while True:
            earliest: Optional[list] = None
            for entry in self._timers:
                if entry[0] <= self.clock.now() + 1e-9 and (
                        earliest is None or (entry[0], entry[1]) <
                        (earliest[0], earliest[1])):
                    earliest = entry
            if earliest is None:
                return ran
            self._timers.remove(earliest)
            earliest[2]()
            ran = True


class AuditLog:
    """只追加审计日志，seq 必须连续——校验时用于发现丢事件/状态跳跃。"""

    def __init__(self) -> None:
        self._events: List[Dict[str, Any]] = []

    def emit(self, clock: Clock, kind: str, **fields: Any) -> Dict[str, Any]:
        event = {"seq": len(self._events) + 1, "t": clock.now(), "kind": kind, **fields}
        self._events.append(event)
        return event

    def events(self) -> List[Dict[str, Any]]:
        return list(self._events)

    def kinds(self) -> List[str]:
        return [e["kind"] for e in self._events]


# --------------------------------------------------------------------------- #
# 几何与手势仲裁（修复 1：方向与阈值仲裁）
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Point:
    t: float
    x: float
    y: float


@dataclass
class ArbitrationResult:
    decision: str
    committed: bool
    axis: Optional[str]          # "h" / "v" / None
    at_edge: bool
    progress: float              # 0..1
    velocity_x: float
    ownership: str               # "back" / "scroll" / "none"
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class GestureArbiter:
    """增量手势仲裁器。

    规则（一旦轴向锁定，整个手势期间不可翻案）：

    * 起手点必须落在左缘热区，否则横向移动一律是页面内滚动；
    * 位移超过 touch_slop 才锁定主轴，水平且向右才具备返回候选资格；
    * 边缘右拖仍需 progress 达 commit_ratio 或末段速度达 fling_velocity 才提交，
      否则结论为 back-cancel（交互层据此回滚，页面不退出、列表位置不丢）。
    """

    def __init__(self, config: Dict[str, Any]) -> None:
        self.config = config
        self.reset()

    def reset(self) -> None:
        self.p0: Optional[Point] = None
        self.last: Optional[Point] = None
        self.dx = 0.0
        self.dy = 0.0
        self.vx = 0.0
        self.axis: Optional[str] = None
        self.locked = False
        self.at_edge = False
        self.progress = 0.0

    def begin(self, point: Point) -> None:
        self.reset()
        self.p0 = point
        self.last = point
        self.at_edge = point.x <= self.config["edge_width"]

    def update(self, point: Point) -> str:
        if self.p0 is None or self.last is None:
            self.begin(point)
            return "pending"
        self.dx = point.x - self.p0.x
        self.dy = point.y - self.p0.y
        dt = point.t - self.last.t
        self.vx = (point.x - self.last.x) / dt if dt > 1e-9 else 0.0
        if not self.locked and max(abs(self.dx), abs(self.dy)) > self.config["touch_slop"]:
            self.locked = True
            self.axis = "h" if abs(self.dx) >= abs(self.dy) else "v"
        if self.locked and self.axis == "h":
            self.progress = max(0.0, min(1.0, self.dx / self.config["screen_width"]))
        self.last = point
        return "locked" if self.locked else "pending"

    def finalize(self) -> ArbitrationResult:
        if not self.locked or self.axis is None:
            return ArbitrationResult(NONE, False, None, self.at_edge, 0.0, 0.0,
                                     "none", "movement-below-slop")
        if self.axis == "v":
            return ArbitrationResult(SCROLL_V, False, "v", self.at_edge, 0.0, self.vx,
                                     "scroll", "vertical-axis-locked")
        # 轴向为水平
        if not self.at_edge or self.dx <= 0:
            # 关键修复：非边缘起手的横滑属于列表；边缘起手但向左拖同样不是返回，
            # 两种情况都永远不可能变成出栈手势
            return ArbitrationResult(SCROLL_H, False, "h", self.at_edge,
                                     self.progress, self.vx, "scroll",
                                     "interior-start-belongs-to-scroll-view"
                                     if not self.at_edge
                                     else "edge-start-but-leftward")
        if self.progress >= self.config["commit_ratio"] or self.vx >= self.config["fling_velocity"]:
            reason = "progress-threshold" if self.progress >= self.config["commit_ratio"] \
                else "fling-velocity"
            return ArbitrationResult(BACK_COMMIT, True, "h", True, self.progress, self.vx,
                                     "back", reason)
        return ArbitrationResult(BACK_CANCEL, False, "h", True, self.progress, self.vx,
                                 "back", "below-commit-threshold")


def arbitrate_trace(trace: List[Point], config: Dict[str, Any]) -> ArbitrationResult:
    """对一条完整触摸轨迹做无状态仲裁，便于单测与重放。"""
    arbiter = GestureArbiter(config)
    if not trace:
        return ArbitrationResult(NONE, False, None, False, 0.0, 0.0, "none", "empty-trace")
    arbiter.begin(trace[0])
    for point in trace[1:]:
        arbiter.update(point)
    return arbiter.finalize()


# --------------------------------------------------------------------------- #
# 手势状态机（修复 4：终态回调复位，代际计数平衡）
# --------------------------------------------------------------------------- #

class GestureStateMachine:
    IDLE = "idle"
    BEGAN = "began"
    CHANGED = "changed"

    def __init__(self, log: AuditLog, clock: Clock) -> None:
        self.log = log
        self.clock = clock
        self.state = self.IDLE
        self.generation = 0
        self.active_generation: Optional[int] = None
        self.begins = 0
        self.terminals = 0

    def begin(self) -> int:
        self.generation += 1
        self.begins += 1
        self.active_generation = self.generation
        self.state = self.BEGAN
        self.log.emit(self.clock, "gesture-begin", generation=self.generation)
        return self.generation

    def change(self) -> None:
        if self.state != self.IDLE:
            self.state = self.CHANGED

    def end(self) -> None:
        self._terminal("gesture-end", "ended")

    def cancel(self, reason: str) -> None:
        self._terminal("gesture-cancel", "cancelled", reason=reason)

    def _terminal(self, kind: str, label: str, **fields: Any) -> None:
        if self.state == self.IDLE or self.active_generation is None:
            # 没有未决手势时的终态回调是空操作，绝不凭空计数
            return
        gen = self.active_generation
        self.terminals += 1
        self.state = self.IDLE
        self.active_generation = None
        self.log.emit(self.clock, kind, generation=gen, label=label, **fields)

    def force_reset(self, reason: str) -> int:
        """后台恢复等场景：为所有未决手势补一个合成终态，保证计数归零。"""
        if self.state == self.IDLE or self.active_generation is None:
            return 0
        gen = self.active_generation
        self.terminals += 1
        self.state = self.IDLE
        self.active_generation = None
        self.log.emit(self.clock, "gesture-synthetic-cancel",
                      generation=gen, label="cancelled", reason=reason)
        return 1

    @property
    def balanced(self) -> bool:
        return self.begins == self.terminals and self.state == self.IDLE


# --------------------------------------------------------------------------- #
# 生命周期缓存（修复 3：数据随栈存活，覆盖不释放，出栈才销毁）
# --------------------------------------------------------------------------- #

class LifecycleCache:
    def __init__(self, log: AuditLog, clock: Clock, survivors: int = 2) -> None:
        self.log = log
        self.clock = clock
        self._data: Dict[str, Any] = {}
        self.live: set = set()          # 仍在页面栈中的页面
        self._survivors: Deque[str] = deque(maxlen=max(0, survivors))
        self.white_screen_events: List[str] = []

    def attach(self, page_id: str, data: Any) -> None:
        self._data[page_id] = data
        self.live.add(page_id)
        self.log.emit(self.clock, "cache-attach", page=page_id)

    def get(self, page_id: str) -> Any:
        return self._data.get(page_id)

    def has(self, page_id: str) -> bool:
        return page_id in self._data

    def mark_appear(self, page_id: str) -> bool:
        ok = self.has(page_id)
        if not ok:
            self.white_screen_events.append(page_id)
        self.log.emit(self.clock, "page-appear", page=page_id, data_present=ok)
        return ok

    def mark_disappear(self, page_id: str) -> None:
        # 仅视图消失：数据必须保留，否则返回时白屏
        self.log.emit(self.clock, "page-disappear", page=page_id,
                      data_retained=self.has(page_id))

    def destroy(self, page_id: str) -> None:
        # 只有真正出栈完成才调用
        self.live.discard(page_id)
        self._data.pop(page_id, None)
        self._survivors.append(page_id)
        self.log.emit(self.clock, "cache-destroy", page=page_id)

    def live_pages(self) -> List[str]:
        return sorted(self.live)


# --------------------------------------------------------------------------- #
# 导航控制器（修复 2：FIFO 串行出栈队列 + 过渡锁；修复 5：交互式回滚）
# --------------------------------------------------------------------------- #

@dataclass
class PopRequest:
    req_id: int
    reason: str


@dataclass
class Transaction:
    txn_id: int
    kind: str               # "interactive" / "programmatic"
    page_id: str
    state: str              # "dragging" / "committing" / "rolling-back"
    reason: str
    progress: float = 0.0


class NavigationController:
    """页面栈 + 串行弹出队列。

    不变量：任何时刻至多一个过渡事务；``stack[-1] == visible``；
    程序式弹出先入队，仅在锁空闲时执行，动画完成回调里释放锁并抽吸下一个。
    交互式拖动期间不改栈，提交才弹出，回滚则栈原样保留。
    """

    def __init__(self, root_page: str, config: Dict[str, Any],
                 log: AuditLog, clock: Clock, scheduler: Scheduler) -> None:
        self.config = config
        self.log = log
        self.clock = clock
        self.scheduler = scheduler
        self.stack: List[str] = [root_page]
        self.visible = root_page
        self.queue: Deque[PopRequest] = deque()
        self.transitioning = False
        self.txn: Optional[Transaction] = None
        self.max_queue_depth = 0
        self._req_seq = 0
        self._txn_seq = 0
        # 系统层注入的生命周期钩子
        self.on_commit: Optional[Callable[[Transaction], None]] = None
        self.on_complete: Optional[Callable[[Transaction], None]] = None
        self.on_rollback_complete: Optional[Callable[[Transaction], None]] = None
        self.on_reject_root: Optional[Callable[[PopRequest], None]] = None

    # -- 入栈 -------------------------------------------------------------- #
    def push(self, page_id: str) -> None:
        self.stack.append(page_id)
        self.visible = page_id
        self.log.emit(self.clock, "push", page=page_id, stack=list(self.stack))

    # -- 程序式弹出：串行队列 --------------------------------------------- #
    def enqueue_pop(self, reason: str) -> PopRequest:
        self._req_seq += 1
        req = PopRequest(self._req_seq, reason)
        self.queue.append(req)
        self.max_queue_depth = max(self.max_queue_depth, len(self.queue))
        self.log.emit(self.clock, "pop-request", req_id=req.req_id,
                      reason=reason, queue_depth=len(self.queue))
        self._pump()
        return req

    def _pump(self) -> None:
        while self.queue and not self.transitioning:
            req = self.queue.popleft()
            if len(self.stack) == 1:
                self.log.emit(self.clock, "pop-reject-root", req_id=req.req_id)
                if self.on_reject_root is not None:
                    self.on_reject_root(req)
                continue
            page_id = self.stack[-1]
            self._txn_seq += 1
            txn = Transaction(self._txn_seq, "programmatic", page_id,
                              "committing", req.reason and f"req:{req.req_id}")
            self.txn = txn
            self.transitioning = True
            self.stack.pop()
            self.visible = self.stack[-1]
            self.log.emit(self.clock, "pop-begin", txn_id=txn.txn_id,
                          req_id=req.req_id, page=page_id, stack=list(self.stack))
            if self.on_commit is not None:
                self.on_commit(txn)
            self.scheduler.after(
                self.config["animation_duration"],
                lambda t=txn: self._finish_commit(t),
                token=("txn", txn.txn_id),
            )

    def _finish_commit(self, txn: Transaction) -> None:
        if self.txn is not txn:
            return
        self.txn = None
        self.transitioning = False
        self.log.emit(self.clock, "pop-complete", txn_id=txn.txn_id, page=txn.page_id)
        if self.on_complete is not None:
            self.on_complete(txn)
        self._pump()  # 串行抽吸下一个排队请求

    # -- 交互式弹出：拖动 / 提交 / 回滚 ----------------------------------- #
    def begin_interactive(self, reason: str) -> Optional[Transaction]:
        if self.transitioning:
            # 动画进行中：拒绝第二次侧滑，杜绝两个页面同时出栈
            self.log.emit(self.clock, "gesture-busy-ignore", reason=reason)
            return None
        if len(self.stack) == 1:
            self.log.emit(self.clock, "pop-reject-root", req_id=None, reason=reason)
            return None
        self._txn_seq += 1
        txn = Transaction(self._txn_seq, "interactive", self.stack[-1], "dragging", reason)
        self.txn = txn
        self.transitioning = True
        self.log.emit(self.clock, "drag-begin", txn_id=txn.txn_id, page=txn.page_id)
        return txn

    def update_interactive(self, txn: Transaction, progress: float) -> None:
        txn.progress = max(0.0, min(1.0, progress))

    def commit_interactive(self, txn: Transaction) -> None:
        if self.txn is not txn:
            return
        txn.state = "committing"
        self.stack.pop()
        self.visible = self.stack[-1]
        self.log.emit(self.clock, "pop-begin", txn_id=txn.txn_id, req_id=None,
                      page=txn.page_id, stack=list(self.stack), interactive=True)
        if self.on_commit is not None:
            self.on_commit(txn)
        self.scheduler.after(
            self.config["animation_duration"],
            lambda t=txn: self._finish_commit(t),
            token=("txn", txn.txn_id),
        )

    def rollback_interactive(self, txn: Transaction, reason: str) -> None:
        if self.txn is not txn:
            return
        txn.state = "rolling-back"
        self.log.emit(self.clock, "rollback-begin", txn_id=txn.txn_id,
                      page=txn.page_id, reason=reason)
        self.scheduler.after(
            self.config["rollback_duration"],
            lambda t=txn: self._finish_rollback(t, reason),
            token=("txn", txn.txn_id),
        )

    def _finish_rollback(self, txn: Transaction, reason: str) -> None:
        if self.txn is not txn:
            return
        self.txn = None
        self.transitioning = False
        txn.progress = 0.0
        self.log.emit(self.clock, "rollback-complete", txn_id=txn.txn_id,
                      page=txn.page_id, reason=reason, stack=list(self.stack))
        if self.on_rollback_complete is not None:
            self.on_rollback_complete(txn)
        self._pump()


# --------------------------------------------------------------------------- #
# 系统门面：把仲裁器、状态机、导航、缓存、生命周期串起来
# --------------------------------------------------------------------------- #

@dataclass
class _Metrics:
    touches_began: int = 0
    back_commits: int = 0
    back_cancels: int = 0
    scrolls: int = 0
    rollbacks: int = 0
    pops: int = 0
    pops_queued: int = 0
    root_rejects: int = 0
    interruptions: int = 0
    foreground_resets: int = 0
    busy_ignored: int = 0


class SwipeBackSystem:
    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 clock: Optional[Clock] = None) -> None:
        self.config = config or DEFAULT_CONFIG
        self.clock = clock or Clock()
        self.scheduler = Scheduler(self.clock)
        self.log = AuditLog()
        self.arbiter = GestureArbiter(self.config)
        self.gsm = GestureStateMachine(self.log, self.clock)
        self.cache = LifecycleCache(self.log, self.clock,
                                    survivors=int(self.config["cache_survivors"]))
        self.nav = NavigationController("page-A", self.config,
                                        self.log, self.clock, self.scheduler)
        self.app_state = APP_ACTIVE
        self._interaction: Optional[Transaction] = None
        self._last_point: Optional[Point] = None
        self.scroll_offset_x = 0.0
        self.metrics = _Metrics()
        self._wire_hooks()
        self.cache.attach("page-A", {"page": "page-A", "payload": "root-data"})
        self.cache.mark_appear("page-A")

    # -- 生命周期钩子 ------------------------------------------------------ #
    def _wire_hooks(self) -> None:
        nav = self.nav

        def on_commit(txn: Transaction) -> None:
            self.cache.mark_disappear(txn.page_id)

        def on_complete(txn: Transaction) -> None:
            # 出栈动画真正完成时才销毁数据；下一页的数据始终还在缓存中
            self.cache.destroy(txn.page_id)
            self.cache.mark_appear(nav.visible)
            self.metrics.pops += 1

        def on_rollback_complete(txn: Transaction) -> None:
            self.cache.mark_appear(nav.visible)

        def on_reject_root(req: PopRequest) -> None:
            self.metrics.root_rejects += 1

        nav.on_commit = on_commit
        nav.on_complete = on_complete
        nav.on_rollback_complete = on_rollback_complete
        nav.on_reject_root = on_reject_root

    # -- 时钟推进（驱动动画定时器）---------------------------------------- #
    def advance(self, dt: float, *, step: float = 0.02) -> None:
        """把时间切成小步连续推进，每步抽吸到期定时器。

        真实运行时时钟是连续流动的，动画回调中入队的下一个动画按「入队时刻 +
        时长」到期；若把大段时间一次性跳变，新定时器会被排到跳变后的未来，
        串行动画链在单次调用内饿死。固定步长驱动同时保证重放的确定性。
        """
        remaining = float(dt)
        while remaining > 1e-12:
            chunk = min(step, remaining)
            self.clock.advance(chunk)
            self.scheduler.run_due()
            remaining -= chunk

    # -- 页面入栈 ---------------------------------------------------------- #
    def push(self, page_id: str, data: Any = None) -> None:
        self.cache.mark_disappear(self.nav.visible)
        self.nav.push(page_id)
        self.cache.attach(page_id, data if data is not None
                          else {"page": page_id, "payload": f"data-of-{page_id}"})
        self.cache.mark_appear(page_id)

    # -- 触摸流 ------------------------------------------------------------ #
    def touch_begin(self, x: float, y: float) -> int:
        if self.app_state != APP_ACTIVE:
            self.log.emit(self.clock, "touch-ignored-background", x=x, y=y)
            return -1
        gen = self.gsm.begin()
        self.metrics.touches_began += 1
        point = Point(self.clock.now(), x, y)
        self.arbiter.begin(point)
        self._last_point = point
        self._interaction = None
        return gen

    def touch_move(self, x: float, y: float) -> None:
        if self.gsm.state == GestureStateMachine.IDLE:
            return
        self.gsm.change()
        point = Point(self.clock.now(), x, y)
        self.arbiter.update(point)
        # 边缘 + 水平向右 + 手势开关打开，才尝试开启交互式返回
        if (self._interaction is None
                and self.config["edge_gesture_enabled"]
                and self.arbiter.locked and self.arbiter.axis == "h"
                and self.arbiter.at_edge and self.arbiter.dx > 0):
            txn = self.nav.begin_interactive("edge-gesture")
            if txn is None:
                self.metrics.busy_ignored += 1
            else:
                self._interaction = txn
        if self._interaction is not None:
            self.nav.update_interactive(self._interaction, self.arbiter.progress)
        elif self.arbiter.locked:
            # 归页面滚动：位移交给滚动视图，列表位置持续保留
            if self._last_point is not None:
                self.scroll_offset_x += point.x - self._last_point.x
        self._last_point = point

    def touch_end(self, x: float, y: float) -> ArbitrationResult:
        if self.gsm.state == GestureStateMachine.IDLE:
            return ArbitrationResult(NONE, False, None, False, 0.0, 0.0, "none", "no-active-touch")
        point = Point(self.clock.now(), x, y)
        self.arbiter.update(point)
        result = self.arbiter.finalize()
        self.log.emit(self.clock, "gesture-decision", **result.to_dict())
        txn = self._interaction
        if txn is not None:
            if result.decision == BACK_COMMIT:
                self.nav.commit_interactive(txn)
                self.metrics.back_commits += 1
            else:
                self.nav.rollback_interactive(txn, reason=result.decision)
                self.metrics.back_cancels += 1
                self.metrics.rollbacks += 1
            self._interaction = None
        elif result.decision in (SCROLL_H, SCROLL_V):
            self.metrics.scrolls += 1
        # 终态回调：无论提交、取消还是被打断，状态机都在这里复位
        self.gsm.end()
        self.arbiter.reset()
        self._last_point = None
        return result

    def touch_cancel(self, reason: str = "system") -> None:
        txn = self._interaction
        if txn is not None:
            self.nav.rollback_interactive(txn, reason=reason)
            self.metrics.rollbacks += 1
            self._interaction = None
        self.gsm.cancel(reason)
        self.arbiter.reset()
        self._last_point = None

    def interrupt(self) -> None:
        """拖动进行中被外部事件打断：回滚动画 + 终态复位。"""
        self.metrics.interruptions += 1
        txn = self._interaction
        if txn is not None:
            self.nav.rollback_interactive(txn, reason="interrupted")
            self.metrics.rollbacks += 1
            self._interaction = None
        if self.gsm.state != GestureStateMachine.IDLE:
            self.gsm.cancel("interrupted")
        self.arbiter.reset()
        self._last_point = None

    # -- 程序式返回（按钮 / 兜底，走同一条串行队列）----------------------- #
    def request_back(self, reason: str = "button") -> PopRequest:
        self.metrics.pops_queued += 1
        return self.nav.enqueue_pop(reason)

    # -- 前后台切换（修复 6：前台重置）------------------------------------ #
    def background(self) -> None:
        self.app_state = APP_BACKGROUND
        self.log.emit(self.clock, "app-background",
                      inflight=self.gsm.state != GestureStateMachine.IDLE,
                      dragging=self._interaction is not None)

    def foreground(self) -> Dict[str, int]:
        self.app_state = APP_ACTIVE
        rolled_back = 0
        if self._interaction is not None:
            # 半成品过渡强制回滚，不允许带着脏状态回到前台
            self.nav.rollback_interactive(self._interaction, reason="foreground-reset")
            self.metrics.rollbacks += 1
            self._interaction = None
            rolled_back = 1
        synthetic = self.gsm.force_reset("foreground-reset")
        self.arbiter.reset()
        self._last_point = None
        self.metrics.foreground_resets += 1
        self.log.emit(self.clock, "foreground-reset",
                      synthetic_terminals=synthetic, rolled_back=rolled_back,
                      state=self.gsm.state)
        return {"synthetic_terminals": synthetic, "rolled_back": rolled_back}

    # -- 快照 / 指标 / 校验 ----------------------------------------------- #
    def render(self) -> Dict[str, Any]:
        return {
            "app_state": self.app_state,
            "stack": list(self.nav.stack),
            "visible": self.nav.visible,
            "queue_depth": len(self.nav.queue),
            "transitioning": self.nav.transitioning,
            "txn": None if self.nav.txn is None else asdict(self.nav.txn),
            "gesture": {
                "state": self.gsm.state,
                "generation": self.gsm.generation,
                "active_generation": self.gsm.active_generation,
                "begins": self.gsm.begins,
                "terminals": self.gsm.terminals,
                "balanced": self.gsm.balanced,
            },
            "arbiter": {
                "axis": self.arbiter.axis,
                "locked": self.arbiter.locked,
                "at_edge": self.arbiter.at_edge,
                "progress": self.arbiter.progress,
            },
            "interaction": None if self._interaction is None
            else self._interaction.txn_id,
            "scroll_offset_x": self.scroll_offset_x,
            "cache_live": self.cache.live_pages(),
            "cache_data_present": {pid: self.cache.has(pid) for pid in self.nav.stack},
        }

    def metrics_snapshot(self) -> Dict[str, Any]:
        data = asdict(self.metrics)
        data["queue_depth"] = len(self.nav.queue)
        data["max_queue_depth"] = self.nav.max_queue_depth
        return data

    def validate(self) -> "ValidationReport":
        violations: List[str] = []
        # 1. 栈非空且栈顶等于可见页
        if not self.nav.stack:
            violations.append("stack-empty")
        elif self.nav.visible != self.nav.stack[-1]:
            violations.append(
                f"visible-mismatch: visible={self.nav.visible} top={self.nav.stack[-1]}")
        # 2. 锁与事务一致
        if self.nav.transitioning is (self.nav.txn is None):
            violations.append("transition-lock-inconsistent")
        # 3. 栈内每个页面的数据必须存活（白屏防线）
        for pid in self.nav.stack:
            if not self.cache.has(pid):
                violations.append(f"missing-cache-data:{pid}")
        # 4. 无触摸时手势机必须空闲
        if self.gsm.state != GestureStateMachine.IDLE and self.app_state == APP_ACTIVE \
                and self._interaction is None and self._last_point is None:
            violations.append(f"gesture-not-idle:{self.gsm.state}")
        # 5. 审计 seq 连续
        seqs = [e["seq"] for e in self.log.events()]
        if seqs != list(range(1, len(seqs) + 1)):
            violations.append("audit-seq-gap")
        # 6. 手势代际收支平衡
        if not self.gsm.balanced:
            violations.append(
                f"generation-unbalanced: begins={self.gsm.begins} "
                f"terminals={self.gsm.terminals}")
        checks = {
            "stack_visible_consistent": not any("visible" in v or "stack-empty" in v
                                                for v in violations),
            "lock_consistent": not any("lock" in v for v in violations),
            "cache_complete": not any("cache-data" in v for v in violations),
            "gesture_idle": not any("gesture-not-idle" in v for v in violations),
            "audit_contiguous": not any("audit-seq" in v for v in violations),
            "generation_balanced": not any("generation" in v for v in violations),
        }
        return ValidationReport(ok=not violations, violations=violations, checks=checks)


# --------------------------------------------------------------------------- #
# 结果对象
# --------------------------------------------------------------------------- #

@dataclass
class SerialPopResult:
    requested: int
    executed: int
    queued_then_drained: int
    root_rejected: int
    stack_before: List[str]
    stack_after: List[str]
    visible: str
    serial_order: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class LifecycleResult:
    covered_page: str
    data_present_while_covered: bool
    data_present_on_return: bool
    white_screen: bool
    retained_pages: List[str]
    rollback_keeps_data: bool
    lifecycle_events: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class StateResetResult:
    final_state: str
    begins: int
    terminals: int
    balanced: bool
    generations: int
    pop_count: int
    stack_depth_delta: int
    pops_match_stack: bool

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RollbackResult:
    rolled_back: bool
    stack_before: List[str]
    stack_after: List[str]
    stack_unchanged: bool
    progress_end: float
    lock_released: bool
    data_intact: bool

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ForegroundResult:
    inflight_drag: bool
    synthetic_terminals: int
    rolled_back: int
    final_state: str
    fresh_touch_safe: bool
    stack: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationReport:
    ok: bool
    violations: List[str]
    checks: Dict[str, bool]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DeterminismReport:
    equal: bool
    diffs: List[str]
    left_snapshot: Dict[str, Any]
    right_snapshot: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ReplayReport:
    ok: bool
    steps: List[Dict[str, Any]]
    final_snapshot: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FallbackReport:
    available: bool
    action: str
    reason: str
    queued: bool
    stack: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# 场景预设（整数入口用；任意 int 都按预设数取模）
# --------------------------------------------------------------------------- #

PRESET_OVERRIDES: Dict[int, Dict[str, Any]] = {
    1: {},
    2: {"edge_gesture_enabled": False},
    3: {"commit_ratio": 0.5},
    4: {"edge_width": 32.0, "fling_velocity": 600.0},
    5: {"animation_duration": 0.5, "rollback_duration": 0.4},
}


def _seed(seed: Any) -> int:
    try:
        return max(1, int(seed))
    except (TypeError, ValueError):
        return 1


def _preset_config(seed: int) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(PRESET_OVERRIDES.get((seed - 1) % len(PRESET_OVERRIDES) + 1, {}))
    return cfg


def _trace(points: List[Tuple[float, float, float]]) -> List[Point]:
    return [Point(t, x, y) for (t, x, y) in points]


def _preset_traces(config: Dict[str, Any]) -> List[List[Point]]:
    w = config["screen_width"]
    edge = config["edge_width"]
    # 1) 边缘完整右滑跨阈值 → 提交
    commit = _trace([(0.0, 2.0, 300.0), (0.1, w * 0.5, 302.0), (0.2, w * 0.8, 301.0)])
    # 2) 边缘短拖未跨阈值 → 取消
    short = _trace([(0.0, 2.0, 300.0), (0.1, w * 0.1, 300.0), (0.2, w * 0.15, 300.0)])
    # 3) 列表内横滑（非边缘起手）→ 永远归滚动
    interior = _trace([(0.0, 120.0, 300.0), (0.1, 60.0, 301.0), (0.2, 10.0, 300.0)])
    # 4) 边缘纵向拖动 → 纵向滚动
    vertical = _trace([(0.0, 2.0, 300.0), (0.1, 4.0, 200.0), (0.2, 3.0, 100.0)])
    # 5) 边缘快速 fling（位移不足但速度达标）→ 提交
    fling = _trace([(0.0, 2.0, 300.0), (0.01, w * 0.2, 300.0)])
    return [commit, short, interior, vertical, fling]


def _run_demo_script(system: SwipeBackSystem) -> SwipeBackSystem:
    """覆盖六类机制的标准演示脚本，供流水线入口使用。"""
    s = system
    s.advance(0.1)
    s.push("page-B")
    s.advance(0.1)
    s.push("page-C")
    # 列表内横滑：归滚动，栈不动，位置保留
    s.advance(0.1)
    s.touch_begin(120.0, 300.0)
    s.touch_move(80.0, 301.0)
    s.advance(0.05)
    s.touch_move(30.0, 300.0)
    s.touch_end(30.0, 300.0)
    # 边缘短拖：未跨阈值 → 回滚
    s.advance(0.1)
    s.touch_begin(2.0, 300.0)
    s.touch_move(40.0, 300.0)
    s.touch_end(50.0, 300.0)
    s.advance(s.config["rollback_duration"] + 0.05)
    # 边缘完整拖动：提交，page-C 出栈
    s.advance(0.1)
    s.touch_begin(2.0, 300.0)
    s.touch_move(120.0, 301.0)
    s.touch_move(260.0, 300.0)
    s.touch_end(310.0, 300.0)
    s.advance(s.config["animation_duration"] + 0.05)
    # 动画之外的快速两次程序式返回：B 出栈，根页 A 的请求被拒
    s.request_back("button")
    s.request_back("button-double")
    s.advance(s.config["animation_duration"] * 2 + 0.1)
    # 前后台重置（此时无未决手势，验证幂等）
    s.background()
    s.advance(0.5)
    s.foreground()
    s.advance(0.1)
    return s


def _coerce_system(arg: Any) -> SwipeBackSystem:
    if isinstance(arg, SwipeBackSystem):
        return arg
    config = load_swipeback(arg if arg is not None else 1)
    return _run_demo_script(build_swipeback(config))


# --------------------------------------------------------------------------- #
# 六个核心机制入口
# --------------------------------------------------------------------------- #

def swb_direction_arbitrate(scenario: Any = 1, *,
                            trace: Optional[List[Point]] = None,
                            config: Optional[Dict[str, Any]] = None) -> ArbitrationResult:
    """修复 1：按方向与阈值仲裁手势归属。"""
    cfg = config or _preset_config(_seed(scenario))
    if trace is not None:
        return arbitrate_trace(list(trace), cfg)
    traces = _preset_traces(cfg)
    return arbitrate_trace(traces[(_seed(scenario) - 1) % len(traces)], cfg)


def swb_pop_serial(scenario: Any = 1) -> SerialPopResult:
    """修复 2：出栈走 FIFO 串行队列，动画期内的请求排队而非并发弹出。"""
    cfg = _preset_config(_seed(scenario))
    s = build_swipeback(cfg)
    s.push("page-B")
    s.push("page-C")
    s.push("page-D")
    before = list(s.nav.stack)
    # 不推进时钟：第一请求立即执行并持锁，之后的请求只能排队
    s.request_back("button-1")
    s.request_back("button-2")
    s.request_back("button-3")
    queued = len(s.nav.queue)
    # 第四个请求最终会在根页上被拒绝（D/C/B 弹出后只剩 A）
    s.request_back("root-probe")
    s.advance(cfg["animation_duration"] * 4 + 0.5)
    after = list(s.nav.stack)
    order = [e["kind"] for e in s.log.events()
             if e["kind"] in ("pop-request", "pop-begin", "pop-complete",
                              "pop-reject-root")]
    executed = s.metrics.pops
    return SerialPopResult(
        requested=4,
        executed=executed,
        queued_then_drained=queued,
        root_rejected=s.metrics.root_rejects,
        stack_before=before,
        stack_after=after,
        visible=s.nav.visible,
        serial_order=order,
    )


def swb_data_lifecycle(scenario: Any = 1) -> LifecycleResult:
    """修复 3：数据按页面栈生命周期缓存，覆盖不释放、出栈才销毁、回滚不丢数据。"""
    cfg = _preset_config(_seed(scenario))
    s = build_swipeback(cfg)
    s.push("page-B", {"page": "page-B", "payload": "B-secret"})
    s.push("page-C", {"page": "page-C", "payload": "C-secret"})
    # B 被 C 覆盖期间数据必须仍在
    covered_present = s.cache.has("page-B")
    # 打断 C 的返回拖动：回滚后 C、B 数据都应完好
    s.touch_begin(2.0, 300.0)
    s.touch_move(120.0, 300.0)
    s.interrupt()
    s.advance(cfg["rollback_duration"] + 0.05)
    rollback_keeps = s.cache.has("page-C") and s.cache.has("page-B")
    # 正常提交返回 C：完成后 B 重新出现且数据可用（不白屏）
    before_events = len(s.log.events())
    s.touch_begin(2.0, 300.0)
    s.touch_move(200.0, 300.0)
    s.touch_end(320.0, 300.0)
    s.advance(cfg["animation_duration"] + 0.05)
    returned_present = s.cache.get("page-B") == {"page": "page-B", "payload": "B-secret"}
    lifecycle_events = [e["kind"] for e in s.log.events()[before_events:]
                        if e["kind"] in ("page-appear", "page-disappear", "cache-destroy")]
    return LifecycleResult(
        covered_page="page-B",
        data_present_while_covered=covered_present,
        data_present_on_return=returned_present,
        white_screen=bool(s.cache.white_screen_events),
        retained_pages=s.cache.live_pages(),
        rollback_keeps_data=rollback_keeps,
        lifecycle_events=lifecycle_events,
    )


def swb_state_reset(scenario: Any = 1) -> StateResetResult:
    """修复 4：状态按终态回调复位，打断也补齐终态，代际计数永远平衡。"""
    cfg = _preset_config(_seed(scenario))
    s = build_swipeback(cfg)
    s.push("page-B")
    s.push("page-C")
    depth_before = len(s.nav.stack)
    # 快速连续的完整手势 + 一个被打断的手势
    s.touch_begin(2.0, 300.0)
    s.touch_move(260.0, 300.0)
    s.touch_end(320.0, 300.0)           # C 提交返回
    s.advance(cfg["animation_duration"] + 0.05)
    s.touch_begin(2.0, 300.0)
    s.touch_move(80.0, 300.0)
    s.interrupt()                        # 打断：内部补 cancel 终态
    s.advance(cfg["rollback_duration"] + 0.05)
    s.touch_begin(120.0, 300.0)
    s.touch_move(60.0, 300.0)
    s.touch_cancel("outer-event")       # 外部取消同样走终态
    s.touch_begin(2.0, 300.0)
    s.touch_end(10.0, 300.0)            # 几乎没动：none，仍有终态
    depth_after = len(s.nav.stack)
    return StateResetResult(
        final_state=s.gsm.state,
        begins=s.gsm.begins,
        terminals=s.gsm.terminals,
        balanced=s.gsm.balanced,
        generations=s.gsm.generation,
        pop_count=s.metrics.pops,
        stack_depth_delta=depth_before - depth_after,
        pops_match_stack=s.metrics.pops == (depth_before - depth_after),
    )


def swb_interrupt_rollback(scenario: Any = 1) -> RollbackResult:
    """修复 5：交互式过渡被打断时执行回滚动画，栈、进度、数据全部复原。"""
    cfg = _preset_config(_seed(scenario))
    cfg["edge_gesture_enabled"] = True  # 回滚机制的演示前提是手势可用
    s = build_swipeback(cfg)
    s.push("page-B")
    stack_before = list(s.nav.stack)
    s.touch_begin(2.0, 300.0)
    s.touch_move(150.0, 300.0)
    txn = s._interaction
    assert txn is not None
    progress_mid = txn.progress
    s.interrupt()
    # 回滚动画进行中：栈已保持不变、锁仍持有（串行，不允许新手势插入）
    mid_stack = list(s.nav.stack)
    s.advance(cfg["rollback_duration"] + 0.05)
    return RollbackResult(
        rolled_back=progress_mid > 0 and any(
            e["kind"] == "rollback-complete" for e in s.log.events()),
        stack_before=stack_before,
        stack_after=list(s.nav.stack),
        stack_unchanged=stack_before == mid_stack == list(s.nav.stack),
        progress_end=0.0,
        lock_released=not s.nav.transitioning and s.nav.txn is None,
        data_intact=all(s.cache.has(pid) for pid in stack_before),
    )


def swb_foreground_reset(scenario: Any = 1) -> ForegroundResult:
    """修复 6：后台恢复时强制重置手势状态并回滚半成品过渡。"""
    cfg = _preset_config(_seed(scenario))
    s = build_swipeback(cfg)
    s.push("page-B")
    # 拖到一半直接切后台
    s.touch_begin(2.0, 300.0)
    s.touch_move(140.0, 300.0)
    inflight = s._interaction is not None
    s.background()
    reset = s.foreground()
    s.advance(cfg["rollback_duration"] + 0.05)
    # 恢复后第一笔触摸是全新一代：不会因残留状态自动触发返回
    gen_before = s.gsm.generation
    gen = s.touch_begin(5.0, 300.0)
    fresh_safe = gen == gen_before + 1 and s.gsm.state == GestureStateMachine.BEGAN
    s.touch_end(8.0, 300.0)  # 微小移动，不构成返回
    return ForegroundResult(
        inflight_drag=inflight,
        synthetic_terminals=reset["synthetic_terminals"],
        rolled_back=reset["rolled_back"],
        final_state=s.gsm.state,
        fresh_touch_safe=fresh_safe,
        stack=list(s.nav.stack),
    )


# --------------------------------------------------------------------------- #
# 九个流水线入口
# --------------------------------------------------------------------------- #

def load_swipeback(source: Any = None) -> Dict[str, Any]:
    """加载配置：None/int 走预设，dict 合并默认值，str 支持 JSON 字符串或文件路径。"""
    if source is None or isinstance(source, int):
        return _preset_config(_seed(source if source is not None else 1))
    if isinstance(source, SwipeBackSystem):
        return dict(source.config)
    if isinstance(source, str):
        if os.path.exists(source):
            with open(source, "r", encoding="utf-8") as fh:
                source = json.load(fh)
        else:
            source = json.loads(source)
    if not isinstance(source, dict):
        raise ValueError(f"unsupported config source: {type(source)!r}")
    unknown = set(source) - set(DEFAULT_CONFIG)
    if unknown:
        raise ValueError(f"unknown config keys: {sorted(unknown)}")
    cfg = dict(DEFAULT_CONFIG)
    for key, value in source.items():
        default = DEFAULT_CONFIG[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"config {key} must be bool")
        elif isinstance(default, (int, float)):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(f"config {key} must be number")
            if key != "cache_survivors" and value <= 0:
                raise ValueError(f"config {key} must be positive")
        cfg[key] = value
    if not 0.0 < cfg["commit_ratio"] <= 1.0:
        raise ValueError("commit_ratio must be in (0, 1]")
    return cfg


def build_swipeback(config: Any = None) -> SwipeBackSystem:
    """根据配置组装完整子系统。"""
    cfg = load_swipeback(config)
    return SwipeBackSystem(cfg)


def render_swipeback(system: Any = None) -> Dict[str, Any]:
    """渲染当前系统的可序列化快照。"""
    return _coerce_system(system).render()


def validate_swipeback(system: Any = None) -> ValidationReport:
    """校验六条核心不变量。"""
    return _coerce_system(system).validate()


def metrics_swipeback(system: Any = None) -> Dict[str, Any]:
    """采集运行指标。"""
    return _coerce_system(system).metrics_snapshot()


def audit_swipeback(system: Any = None) -> List[Dict[str, Any]]:
    """返回只追加审计日志。"""
    return _coerce_system(system).log.events()


def fallback_swipeback(system: Any = None) -> FallbackReport:
    """手势不可用时的兜底：程序式返回走同一条串行队列；根页安全拒绝。"""
    if isinstance(system, SwipeBackSystem):
        s = system
        at_root = len(s.nav.stack) == 1
        if at_root:
            return FallbackReport(False, "noop", "root-page", False, list(s.nav.stack))
        req = s.request_back("fallback-button")
        return FallbackReport(True, "enqueue-pop", req.reason,
                              len(s.nav.queue) >= 0, list(s.nav.stack))
    # 整数预设：在演示系统上执行一次兜底返回
    s = _coerce_system(system)
    if len(s.nav.stack) == 1:
        return FallbackReport(False, "noop", "root-page", False, list(s.nav.stack))
    req = s.request_back("fallback-button")
    s.advance(s.config["animation_duration"] + 0.05)
    return FallbackReport(True, "enqueue-pop", req.reason, True, list(s.nav.stack))


def _canonical_script() -> List[Tuple[str, tuple, Dict[str, Any]]]:
    """确定性演示脚本：(方法名, 位置参数, 关键字参数)；advance 由步骤内部处理。"""
    return [
        ("push", ("page-B",), {}),
        ("push", ("page-C",), {}),
        ("touch_begin", (120.0, 300.0), {}),
        ("touch_move", (60.0, 300.0), {}),
        ("touch_end", (40.0, 300.0), {}),
        ("touch_begin", (2.0, 300.0), {}),
        ("touch_move", (60.0, 300.0), {}),
        ("touch_end", (70.0, 300.0), {}),
        ("touch_begin", (2.0, 300.0), {}),
        ("touch_move", (180.0, 300.0), {}),
        ("touch_end", (320.0, 300.0), {}),
        ("request_back", (), {"reason": "button"}),
        ("background", (), {}),
        ("foreground", (), {}),
    ]


def _run_script(system: SwipeBackSystem,
                script: List[Tuple[str, tuple, Dict[str, Any]]]) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    for index, (name, args, kwargs) in enumerate(script, start=1):
        system.advance(0.1)  # 固定节拍 → 时间戳确定
        fn = getattr(system, name)
        result = fn(*args, **kwargs)
        system.advance(system.config["animation_duration"] + 0.05)
        steps.append({
            "step": index,
            "call": name,
            "result": None if result is None else (
                result.to_dict() if hasattr(result, "to_dict") else str(result)),
            "visible": system.nav.visible,
            "stack": list(system.nav.stack),
        })
    return steps


def determinism_swipeback(seed: Any = 1) -> DeterminismReport:
    """同一脚本在两个全新系统上执行，快照与审计必须逐字节一致。"""
    cfg = _preset_config(_seed(seed))
    script = _canonical_script()
    left = build_swipeback(cfg)
    right = build_swipeback(cfg)
    left_steps = _run_script(left, script)
    right_steps = _run_script(right, script)
    diffs: List[str] = []
    if left.render() != right.render():
        diffs.append("snapshot-diverged")
    if left.log.kinds() != right.log.kinds():
        diffs.append("audit-kind-diverged")
    if [{k: v for k, v in e.items() if k != "t"} for e in left.log.events()] != \
       [{k: v for k, v in e.items() if k != "t"} for e in right.log.events()]:
        diffs.append("audit-field-diverged")
    if left_steps != right_steps:
        diffs.append("step-result-diverged")
    return DeterminismReport(not diffs, diffs, left.render(), right.render())


def replay_swipeback(script: Any = None) -> ReplayReport:
    """按事件脚本在全新系统上重放，返回逐步结果与最终快照。"""
    cfg = _preset_config(1)
    system = build_swipeback(cfg)
    if script is None or not isinstance(script, (list, tuple, str)):
        used = _canonical_script()
    elif isinstance(script, str):
        used = [tuple(step) for step in json.loads(script)]
    else:
        used = list(script)
    steps = _run_script(system, used)
    report = system.validate()
    return ReplayReport(report.ok, steps, system.render())
