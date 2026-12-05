# pairwise-grid-cell-edit

## 领域

应用开发

## 主题

表格单元格编辑与校验

## 说明

提交按失焦保存、校验按阻止写入、撤销按单步操作。

## 目录

- `web/__init__.py`
- `web/celledit.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_celledit.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
