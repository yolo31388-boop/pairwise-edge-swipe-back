# pairwise-edge-swipe-back

## 领域

应用开发

## 主题

侧滑返回与页面栈

## 六类缺陷与修复机制

| # | 缺陷现象 | 修复机制 | 实现位置 |
|---|----------|----------|----------|
| 1 | 列表横滑到一半被判定返回，页面退出且列表位置丢失 | 手势按方向与阈值仲裁：左缘门禁 + 轴向锁定 + 提交阈值/速度 | `GestureArbiter` / `swb_direction_arbitrate` |
| 2 | 返回动画中再次侧滑，两个页面同时出栈，栈顶与显示不一致 | 出栈按串行队列：FIFO 队列 + 过渡锁，动画期请求排队、新手势拒绝 | `NavigationController` / `swb_pop_serial` |
| 3 | 返回时页面依赖的数据已被释放，上一页恢复后白屏 | 数据按生命周期缓存：覆盖只发 disappear，出栈动画完成才 destroy | `LifecycleCache` / `swb_data_lifecycle` |
| 4 | 快速连续返回按结束回调计数，打断后计数不平、停在中间态 | 状态按结束回调复位：代际（generation）begin/terminal 严格配对 | `GestureStateMachine` / `swb_state_reset` |
| 5 | 过渡被打断 | 打断按回滚动画：拖动期不改栈，回滚结束才解锁，栈与数据原样保留 | `NavigationController.rollback_interactive` / `swb_interrupt_rollback` |
| 6 | 后台恢复后手势状态未重置，一碰屏幕就触发返回 | 恢复按前台重置：合成终态回收未决手势 + 回滚半成品过渡 | `SwipeBackSystem.foreground` / `swb_foreground_reset` |

## 目录

- `mobile/__init__.py`
- `mobile/swipeback.py`：手势/导航子系统实现（仲裁器、状态机、导航栈、生命周期缓存、确定性时钟）
- `tests/test_swipeback.py`：15 个入口契约用例
- `tests/test_behavior.py`：六类缺陷的行为级回归用例（42 个）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

结果：**57 passed**（15 契约 + 42 行为）。

## 关键设计

- **时钟与定时器可注入**：`Clock` 只随 `SwipeBackSystem.advance` 前进，
  `advance` 以固定 20ms 步长连续驱动，模拟真实的连续时间流，
  保证串行动画链在大步长推进下不会饿死，同时让重放具备确定性。
- **不变量校验**（`validate_swipeback`）：栈非空且栈顶等于可见页、
  过渡锁与事务一致、栈内每页数据存活、无触摸时手势机空闲、
  审计 seq 连续、手势代际收支平衡。
- **确定性与重放**：`determinism_swipeback` 在两个全新系统上跑同一脚本并逐字段比对；
  `replay_swipeback` 支持以 JSON 事件脚本在全新系统上重放。
- 所有公共入口对整数预设入参（任意 int，含 0/负数）均健壮，
  也接受领域对象、dict 配置或 JSON/文件路径。
