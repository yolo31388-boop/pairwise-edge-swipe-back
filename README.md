# pairwise-edge-swipe-back

## 领域

应用开发

## 主题

侧滑返回与页面栈

## 说明

手势按方向阈值仲裁、出栈按串行队列、数据按生命周期缓存。

## 目录

- `mobile/__init__.py`
- `mobile/swipeback.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_swipeback.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
