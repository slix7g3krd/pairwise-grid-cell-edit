"""表格单元格编辑与校验 —— 六项反馈修复的可执行参考实现。

题目对应六条修复（函数名即修复机制）：

1. ``ced_blur_save``      提交按失焦保存：双击进编辑、输入后按 Tab 跳到下一格时，
   上一格必须先提交保存；失焦（blur）与回车一样是提交时机，编辑缓冲不再丢失。
2. ``ced_validate_block`` 校验按阻止写入：非法日期等输入只画红框不够，提交时必须
   拦截，旧值保留、撤销栈不留脏记录；红框是提示，写入才是结论。
3. ``ced_switch_commit``  切换按先提交：编辑到一半点击另一行/另一格，先把当前编辑
   提交（校验不过则拒绝切换并留在原格），再移动活动单元格，内容不再静默丢失。
4. ``ced_paste_split``    粘贴按行列拆分：剪贴板 TSV 按换行拆行、制表符拆列，从
   活动单元格起逐格写入；不再把整段文本塞进一个格子，也不会让首格卡在编辑态。
5. ``ced_undo_step``      撤销按单步操作：每个单元格的值变更是一个撤销步，批量粘贴
   展开成 N 个撤销步；一次撤销只回退最后一格，而不是整批粘贴。
6. ``ced_active_cell``    编辑按活动单元格：双击/选中的格子成为唯一活动单元格，
   键盘输入与粘贴锚点都落在活动格，全局同时只有一个编辑会话。

除六个场景入口外，还提供 load/build/render/validate/metrics/audit/
fallback/determinism/replay 九个生命周期入口，以及一个真实可驱动的
:class:`CellGrid` 引擎与纯标准库实现。所有公开入口对任意垃圾参数
都返回 dict，不抛异常；``fn(1)`` 返回 ``ok is True`` 的结果字典。
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import date
from typing import Any, Callable, Mapping

MODULE = "web.celledit"
SCHEMA = "ced-grid/1"
ENTRY_CONTRACT_VERSION = "1.0"

# 列类型白名单。
COLUMN_TYPES = ("text", "date", "number")

# 严格日期格式：YYYY-MM-DD（date.fromisoformat 在不同版本宽严不一，先正则收口）。
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

# 渲染常量。
GRID_MAX_WIDTH = 720
CELL_PADDING = 8
INVALID_BORDER = "#d64545"
ACTIVE_OUTLINE = "#2b6cb0"

# canonical 演示表：4 列 6 行，粘贴 3x2 时从第 4 行（row=3）起正好放得下。
CANONICAL_GRID_ID = "ced-grid-canon"
CANONICAL_COLUMNS = [
    {"key": "task", "title": "任务", "type": "text", "required": True, "width": 180},
    {"key": "owner", "title": "负责人", "type": "text", "required": False, "width": 120},
    {"key": "due", "title": "截止日期", "type": "date", "required": False, "width": 150},
    {"key": "hours", "title": "工时", "type": "number", "required": False, "width": 100},
]
CANONICAL_ROWS = [
    {"id": "r1", "values": {"task": "需求梳理", "owner": "甲", "due": "2026-12-10", "hours": 4}},
    {"id": "r2", "values": {"task": "原型设计", "owner": "乙", "due": "2026-12-15", "hours": 6}},
    {"id": "r3", "values": {"task": "开发联调", "owner": "丙", "due": "2026-12-22", "hours": 12}},
    {"id": "r4", "values": {"task": "验收上线", "owner": "丁", "due": "2026-12-30", "hours": 3}},
    {"id": "r5", "values": {"task": "", "owner": "", "due": "", "hours": ""}},
    {"id": "r6", "values": {"task": "", "owner": "", "due": "", "hours": ""}},
]

# 批量粘贴 canonical 数据：3 行 x 2 列（6 个单元格 -> 6 个撤销步）。
CANONICAL_PASTE_TEXT = "回归测试\t戊\n文档整理\t己\n发布准备\t庚"
PASTE_MATRIX_SHAPE = (3, 2)

# 非法日期探针：红框出现但旧实现仍写入。
BAD_DATE_TEXT = "2026-13-40"
GOOD_DATE_TEXT = "2026-12-16"

CORE_ENTRIES = [
    "ced_blur_save",
    "ced_validate_block",
    "ced_switch_commit",
    "ced_paste_split",
    "ced_undo_step",
    "ced_active_cell",
]

LIFECYCLE_ENTRIES = [
    "load_celledit",
    "build_celledit",
    "render_celledit",
    "validate_celledit",
    "metrics_celledit",
    "audit_celledit",
    "fallback_celledit",
    "determinism_celledit",
    "replay_celledit",
]

ALL_ENTRIES = CORE_ENTRIES + LIFECYCLE_ENTRIES  # 共 15 个契约入口

REQUIREMENTS = [
    {"id": "blur-save", "entry": "ced_blur_save",
     "title": "提交按失焦保存",
     "fix": "Tab/失焦与回车一样触发提交，跳格前先保存上一格的编辑内容。"},
    {"id": "validate-block", "entry": "ced_validate_block",
     "title": "校验按阻止写入",
     "fix": "非法值提交时拦截写入、保留旧值且不进撤销栈，红框只做提示不代替校验。"},
    {"id": "switch-commit", "entry": "ced_switch_commit",
     "title": "切换按先提交",
     "fix": "点击其它行/格先提交当前编辑再移动活动单元格，非法编辑未处理前拒绝切换。"},
    {"id": "paste-split", "entry": "ced_paste_split",
     "title": "粘贴按行列拆分",
     "fix": "剪贴板按换行/制表符拆成行列矩阵，从活动格逐格写入，首格不进入编辑态。"},
    {"id": "undo-step", "entry": "ced_undo_step",
     "title": "撤销按单步操作",
     "fix": "一个单元格值变更就是一个撤销步，粘贴展开为多步，一次撤销只回退最后一格。"},
    {"id": "active-cell", "entry": "ced_active_cell",
     "title": "编辑按活动单元格",
     "fix": "唯一活动单元格承载键盘输入与粘贴锚点，全局同时只有一个编辑会话。"},
]

PIPELINE_STAGES = [
    "load", "build", "blur-save", "validate-block", "switch-commit",
    "paste-split", "undo-step", "active-cell", "canonical_replay",
]

PIPELINE_CONFIG = {
    "load": {"bundle": "celledit-demo-bundle", "files": 6},
    "build": {"requirements": 6},
    "blur-save": {"commit_on_blur": True, "commit_on_tab": True},
    "validate-block": {"block_invalid_write": True, "strict_date": "YYYY-MM-DD"},
    "switch-commit": {"commit_before_switch": True, "refuse_switch_on_invalid": True},
    "paste-split": {"row_separator": "newline", "col_separator": "tab"},
    "undo-step": {"step_granularity": "per-cell"},
    "active-cell": {"single_edit_session": True, "paste_anchor": "active-cell"},
    "canonical_replay": {"events": 24, "transitions": 24},
}

BUNDLE_FILES = [
    {"name": "events.jsonl", "kind": "event-log"},
    {"name": "grid.json", "kind": "grid-snapshot"},
    {"name": "cells.json", "kind": "cell-values-validation"},
    {"name": "stack.json", "kind": "undo-redo-stack"},
    {"name": "config.json", "kind": "pipeline-config"},
    {"name": "manifest.json", "kind": "manifest"},
]

FALLBACK_PROBE_COUNT = 17


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _to_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    try:
        return str(value)
    except Exception:  # noqa: BLE001
        return default


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = _to_str(value).strip()
    if not text:
        return default
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return default


def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (set, frozenset)):
        return sorted(obj, key=_to_str)
    if isinstance(obj, tuple):
        return list(obj)
    return _to_str(obj)


def _deep_copy(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=_json_default))
    except Exception:  # noqa: BLE001
        import copy
        return copy.deepcopy(value)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=_json_default)


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _checks(pairs: list[tuple[str, bool, Any]]) -> list[dict[str, Any]]:
    return [{"name": name, "ok": bool(ok), "detail": _to_str(detail)[:200]}
            for name, ok, detail in pairs]


def _all_checks_ok(checks: list[Mapping[str, Any]]) -> bool:
    return all(bool(c.get("ok")) for c in checks)


def normalize_config(args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """把公开入口的任意调用参数归一为场景配置。

    约定：``fn(1)`` / ``fn()`` / ``fn(None)`` 走 canonical 演示；
    位置参数为 list 时视为自定义脚本（replay）；为 Mapping 时合并为配置；
    其余垃圾输入只记录、不影响 canonical 流程。
    """
    cfg: dict[str, Any] = {}
    for key, value in (kwargs or {}).items():
        if isinstance(key, str):
            cfg[key] = value
    if len(args) == 1:
        arg = args[0]
        if isinstance(arg, Mapping):
            for key, value in arg.items():
                if isinstance(key, str):
                    cfg.setdefault(key, value)
        elif isinstance(arg, (list, tuple)):
            cfg["script"] = list(arg)
        elif isinstance(arg, bool):
            cfg["seed"] = int(arg)
        elif isinstance(arg, int):
            cfg["seed"] = arg
        elif isinstance(arg, str):
            cfg["label"] = arg
        elif arg is None:
            cfg["seed"] = 1
        else:
            cfg["garbage_type"] = type(arg).__name__
    elif len(args) > 1:
        cfg["args"] = list(args)
    cfg.setdefault("seed", 1)
    return cfg


def _call_entry(name: str, runner: Callable[[dict[str, Any]], dict[str, Any]],
                args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """统一入口包装：任何异常都转成 ok=False 的 dict，绝不抛出。"""
    try:
        cfg = normalize_config(args, kwargs)
        result = runner(cfg)
        if not isinstance(result, dict):
            result = {"ok": True, "value": result}
        result.setdefault("ok", True)
        result["entry"] = name
        return result
    except Exception as exc:  # noqa: BLE001  契约：入口永不抛出
        return {"ok": False, "entry": name,
                "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# 表格模型：列 / 行 / 单元格
# ---------------------------------------------------------------------------

def make_column(key: Any, title: Any = None, *, type: Any = "text",
                required: bool = False, width: int = 140) -> dict[str, Any]:
    ctype = _to_str(type, "text")
    if ctype not in COLUMN_TYPES:
        ctype = "text"
    key_text = _to_str(key)
    return {"key": key_text, "title": _to_str(title) or key_text,
            "type": ctype, "required": bool(required),
            "width": max(20, _to_int(width, 140))}


def make_row(row_id: Any, values: Mapping[str, Any] | None = None) -> dict[str, Any]:
    vals: dict[str, Any] = {}
    for key, value in (values or {}).items():
        vals[_to_str(key)] = value
    return {"id": _to_str(row_id), "values": vals}


def new_grid(columns: list[dict[str, Any]] | None = None,
             rows: list[dict[str, Any]] | None = None,
             grid_id: Any = CANONICAL_GRID_ID) -> dict[str, Any]:
    cols: list[dict[str, Any]] = []
    for col in columns or CANONICAL_COLUMNS:
        mapping = _as_mapping(col)
        cols.append(make_column(mapping.get("key", f"c{len(cols)}"),
                                mapping.get("title"),
                                type=mapping.get("type", "text"),
                                required=bool(mapping.get("required", False)),
                                width=_to_int(mapping.get("width"), 140)))
    row_list: list[dict[str, Any]] = []
    for index, row in enumerate(rows or CANONICAL_ROWS):
        mapping = _as_mapping(row)
        row_id = mapping.get("id", f"r{index + 1}")
        values = mapping.get("values")
        row_list.append(make_row(row_id, values if isinstance(values, Mapping) else {}))
    return {"schema": SCHEMA, "grid_id": _to_str(grid_id),
            "columns": cols, "rows": row_list}


def grid_dimensions(grid: Mapping[str, Any]) -> dict[str, int]:
    cols = grid.get("columns", []) if isinstance(grid, Mapping) else []
    rows = grid.get("rows", []) if isinstance(grid, Mapping) else []
    return {"rows": len(rows or []), "columns": len(cols or [])}


def _column_at(grid: Mapping[str, Any], col: Any) -> tuple[int, dict[str, Any] | None]:
    """col 可以是列下标，也可以是列 key。"""
    columns = grid.get("columns", []) if isinstance(grid, Mapping) else []
    if isinstance(col, str) and not col.lstrip("-").isdigit():
        for index, column in enumerate(columns):
            if isinstance(column, Mapping) and _to_str(column.get("key")) == col:
                return index, column
        return -1, None
    index = _to_int(col, -1)
    if 0 <= index < len(columns):
        return index, columns[index]
    return -1, None


def cell_ref(row: Any, col: Any) -> str:
    return f"R{_to_int(row) + 1}C{_to_int(col) + 1}"


def get_cell(grid: Mapping[str, Any], row: Any, col: Any) -> Any:
    rows = grid.get("rows", []) if isinstance(grid, Mapping) else []
    r = _to_int(row, -1)
    if not (0 <= r < len(rows)):
        return None
    cindex, column = _column_at(grid, col)
    if column is None:
        return None
    values = _as_mapping(rows[r].get("values"))
    return values.get(column["key"], "")


def _to_edit_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return _to_str(value)


# ---------------------------------------------------------------------------
# 校验：严格日期 / 数字 / 必填
# ---------------------------------------------------------------------------

def validate_cell_value(column: Mapping[str, Any], raw: Any) -> dict[str, Any]:
    """校验单个输入。返回 valid/reasons/normalized；空串对可选列合法。"""
    col = _as_mapping(column)
    ctype = col.get("type", "text")
    if ctype not in COLUMN_TYPES:
        ctype = "text"
    text = _to_edit_text(raw)
    reasons: list[str] = []
    normalized: Any = text
    if text.strip() == "":
        if col.get("required"):
            reasons.append("required")
            return {"valid": False, "reasons": reasons,
                    "normalized": None, "raw": text}
        return {"valid": True, "reasons": [], "normalized": None, "raw": text}
    if ctype == "date":
        match = DATE_RE.match(text)
        parsed = None
        if match:
            try:
                parsed = date(int(match.group(1)), int(match.group(2)),
                              int(match.group(3)))
            except ValueError:
                parsed = None
        if parsed is None:
            reasons.append("invalid-date")
        else:
            normalized = parsed.isoformat()
    elif ctype == "number":
        try:
            number = float(text)
            if number != number or number in (float("inf"), float("-inf")):
                reasons.append("invalid-number")
            else:
                normalized = int(number) if number.is_integer() else number
        except ValueError:
            reasons.append("invalid-number")
    if col.get("required") and text.strip() == "":
        reasons.append("required")
    return {"valid": not reasons, "reasons": reasons,
            "normalized": normalized, "raw": text}


def validate_grid(grid: Any) -> dict[str, Any]:
    """校验表格结构：列定义、行 id 唯一、值都属于已知列且满足列类型。"""
    checks: list[tuple[str, bool, Any]] = []
    well_formed = isinstance(grid, Mapping)
    checks.append(("grid-is-mapping", well_formed,
                   type(grid).__name__ if grid is not None else "None"))
    columns = grid.get("columns", []) if well_formed else []
    rows = grid.get("rows", []) if well_formed else []
    cols_ok = isinstance(columns, list) and len(columns) > 0 and all(
        isinstance(c, Mapping) and _to_str(c.get("key")) for c in columns)
    checks.append(("columns-nonempty-with-keys", bool(cols_ok),
                   f"columns={len(columns) if isinstance(columns, list) else 'n/a'}"))
    rows_ok = isinstance(rows, list)
    checks.append(("rows-is-list", rows_ok, type(rows).__name__))
    missing_id = False
    duplicate_id = False
    seen_ids: set[str] = set()
    unknown_key = False
    bad_value = False
    bad_details: list[str] = []
    known_keys = {_to_str(c.get("key")) for c in columns} if cols_ok else set()
    if rows_ok and cols_ok:
        for row in rows:
            if not isinstance(row, Mapping):
                rows_ok = False
                continue
            rid = _to_str(row.get("id"))
            if not rid:
                missing_id = True
            elif rid in seen_ids:
                duplicate_id = True
            else:
                seen_ids.add(rid)
            values = row.get("values")
            if not isinstance(values, Mapping):
                rows_ok = False
                continue
            for key, value in values.items():
                key_text = _to_str(key)
                if key_text not in known_keys:
                    unknown_key = True
                    bad_details.append(f"{rid}.{key_text}=unknown-column")
                    continue
                column = next(c for c in columns if _to_str(c.get("key")) == key_text)
                result = validate_cell_value(column, value)
                if not result["valid"]:
                    bad_value = True
                    bad_details.append(
                        f"{rid}.{key_text}={_to_edit_text(value)!r}:{','.join(result['reasons'])}")
    checks.append(("row-ids-present-and-unique",
                   not missing_id and not duplicate_id,
                   f"missing={missing_id} dup={duplicate_id}"))
    checks.append(("cell-keys-known", not unknown_key,
                   f"unknown={unknown_key}"))
    checks.append(("cell-values-pass-column-validators", not bad_value,
                   ";".join(bad_details[:4])))
    valid = well_formed and bool(cols_ok) and rows_ok and not (
        missing_id or duplicate_id or unknown_key or bad_value)
    return {"valid": valid, "checks": _checks(checks)}


# ---------------------------------------------------------------------------
# 剪贴板 TSV 拆分
# ---------------------------------------------------------------------------

def parse_clipboard(text: Any) -> dict[str, Any]:
    """把剪贴板文本拆成行列矩阵。

    换行（\\r\\n/\\n/\\r）拆行、制表符拆列；``splitlines`` 天然丢掉
    末尾单个空行，避免复制表格时多出一行空白。
    """
    raw = _to_str(text)
    if raw == "":
        return {"matrix": [], "rows": 0, "cols": 0, "raw_chars": 0}
    lines = raw.splitlines()
    matrix = [line.split("\t") for line in lines]
    cols = max((len(row) for row in matrix), default=0)
    # 补齐短行，保证矩阵每行列数一致。
    for row in matrix:
        if len(row) < cols:
            row.extend([""] * (cols - len(row)))
    return {"matrix": matrix, "rows": len(matrix), "cols": cols,
            "raw_chars": len(raw)}


# ---------------------------------------------------------------------------
# 编辑会话与表格引擎
# ---------------------------------------------------------------------------

class EditSession:
    """一次双击进入的单元格编辑：绑定坐标、原始值与当前缓冲。"""

    __slots__ = ("row", "col", "key", "row_id", "original", "buffer",
                 "invalid_reasons")

    def __init__(self, row: int, col: int, key: str, row_id: str,
                 original: Any) -> None:
        self.row = row
        self.col = col
        self.key = key
        self.row_id = row_id
        self.original = original
        self.buffer = _to_edit_text(original)
        self.invalid_reasons: list[str] = []

    def to_dict(self) -> dict[str, Any]:
        return {"row": self.row, "col": self.col, "key": self.key,
                "row_id": self.row_id, "ref": cell_ref(self.row, self.col),
                "buffer": self.buffer, "original": _deep_copy(self.original),
                "invalid_reasons": list(self.invalid_reasons),
                "invalid": bool(self.invalid_reasons)}


class CellGrid:
    """表格单元格编辑引擎。所有场景与 canonical 重放都驱动它。"""

    def __init__(self, grid: dict[str, Any] | None = None, *,
                 active: Mapping[str, Any] | None = None) -> None:
        self.grid = grid if isinstance(grid, dict) else new_grid()
        self.active_cell = {"row": 0, "col": 0}
        self._move_active(active or {"row": 0, "col": 0}, count_move=False)
        self.editing: EditSession | None = None
        self.invalid_cells: set[tuple[int, int]] = set()
        self.undo_stack: list[dict[str, Any]] = []
        self.redo_stack: list[dict[str, Any]] = []
        self.seq = 0
        self.gesture_seq = 0
        self.revision = 0
        self.counters: dict[str, int] = {
            "edit_sessions": 0,
            "buffer_updates": 0,
            "validation_checks": 0,
            "validation_failures": 0,
            "commits": 0,
            "commits_on_blur": 0,
            "blocked_invalid": 0,
            "cancels": 0,
            "tab_moves": 0,
            "switch_moves": 0,
            "active_moves": 0,
            "paste_operations": 0,
            "paste_rows": 0,
            "paste_cells_written": 0,
            "paste_cells_skipped": 0,
            "cell_writes": 0,
            "undo_performed": 0,
            "undo_noops": 0,
            "redo_performed": 0,
            "redo_noops": 0,
            "redo_clears": 0,
        }
        self.action_log: list[dict[str, Any]] = []

    # -- 基础 -------------------------------------------------------------

    def _log(self, action: str, **payload: Any) -> None:
        self.action_log.append({"action": action, **_deep_copy(payload)})

    @property
    def dimensions(self) -> dict[str, int]:
        return grid_dimensions(self.grid)

    def set_grid(self, grid: dict[str, Any],
                 active: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """换表属于会话边界：编辑态与撤销栈不得跨表残留。"""
        self.grid = grid if isinstance(grid, dict) else new_grid()
        self.editing = None
        self.invalid_cells.clear()
        self.undo_stack.clear()
        self.redo_stack.clear()
        self.seq = 0
        self.gesture_seq = 0
        self.revision += 1
        self._move_active(active or {"row": 0, "col": 0}, count_move=False)
        return {"ok": True, "active_cell": _deep_copy(self.active_cell),
                "revision": self.revision}

    def _resolve(self, row: Any, col: Any) -> tuple[int, int, str, str] | None:
        dims = self.dimensions
        cindex, column = _column_at(self.grid, col)
        r = _to_int(row, -1)
        if column is None or not (0 <= r < dims["rows"]) or cindex < 0:
            return None
        row_id = _to_str(self.grid["rows"][r].get("id"))
        return r, cindex, row_id, _to_str(column.get("key"))

    def _move_active(self, target: Mapping[str, Any], *, count_move: bool = True,
                     kind: str = "active") -> dict[str, Any]:
        dims = self.dimensions
        r = max(0, min(_to_int(target.get("row"), 0), max(0, dims["rows"] - 1)))
        c = max(0, min(_to_int(target.get("col"), 0), max(0, dims["columns"] - 1)))
        previous = _deep_copy(self.active_cell)
        self.active_cell = {"row": r, "col": c}
        if count_move and previous != self.active_cell:
            self.counters["active_moves"] += 1
            self._log("active-move", **{"from": previous, "to": dict(self.active_cell),
                                        "kind": kind})
        return _deep_copy(self.active_cell)

    def set_active(self, row: Any, col: Any) -> dict[str, Any]:
        """纯移动活动单元格（无编辑会话时）。"""
        resolved = self._resolve(row, col)
        if resolved is None:
            return {"ok": False, "reason": "cell-out-of-range",
                    "active_cell": _deep_copy(self.active_cell)}
        return {"ok": True, "active_cell": self._move_active(
            {"row": resolved[0], "col": resolved[1]}, kind="set-active")}

    def get_value(self, row: Any, col: Any) -> Any:
        return get_cell(self.grid, row, col)

    def _write_value(self, r: int, key: str, normalized: Any) -> None:
        values = self.grid["rows"][r].setdefault("values", {})
        values[key] = normalized

    def _column_of(self, cindex: int) -> dict[str, Any]:
        return self.grid["columns"][cindex]

    # -- 编辑会话（修复 #6：唯一活动单元格 / 唯一编辑会话） ---------------

    def begin_edit(self, row: Any = None, col: Any = None) -> dict[str, Any]:
        """双击进入编辑。目标缺省为活动格；别处仍在编辑则先提交再开新会话。"""
        if row is None or col is None:
            target_r, target_c = self.active_cell["row"], self.active_cell["col"]
        else:
            resolved = self._resolve(row, col)
            if resolved is None:
                return {"ok": False, "reason": "cell-out-of-range"}
            target_r, target_c = resolved[0], resolved[1]
        if self.editing is not None and (
                self.editing.row != target_r or self.editing.col != target_c):
            committed = self.commit_edit(reason="switch")
            if committed.get("blocked"):
                # 非法编辑未处理：拒绝把活动格让出去。
                return {"ok": False, "reason": "switch-blocked-by-invalid-edit",
                        "active_cell": _deep_copy(self.active_cell),
                        "invalid_reasons": committed.get("reasons", [])}
        self._move_active({"row": target_r, "col": target_c}, kind="begin-edit")
        row_id = _to_str(self.grid["rows"][target_r].get("id"))
        key = _to_str(self._column_of(target_c).get("key"))
        original = get_cell(self.grid, target_r, target_c)
        self.editing = EditSession(target_r, target_c, key, row_id, original)
        self.invalid_cells.discard((target_r, target_c))
        self.counters["edit_sessions"] += 1
        self._log("begin-edit", row=target_r, col=target_c, ref=cell_ref(target_r, target_c))
        return {"ok": True, "editing": self.editing.to_dict(),
                "active_cell": _deep_copy(self.active_cell)}

    def update_edit(self, text: Any) -> dict[str, Any]:
        """更新编辑缓冲并实时校验（只画红框，不写值）。"""
        if self.editing is None:
            return {"ok": False, "reason": "no-active-edit",
                    "active_cell": _deep_copy(self.active_cell)}
        buffer = _to_edit_text(text)
        self.editing.buffer = buffer
        column = self._column_of(self.editing.col)
        verdict = validate_cell_value(column, buffer)
        self.editing.invalid_reasons = list(verdict["reasons"])
        self.counters["buffer_updates"] += 1
        self.counters["validation_checks"] += 1
        if not verdict["valid"]:
            self.invalid_cells.add((self.editing.row, self.editing.col))
            self.counters["validation_failures"] += 1
        else:
            self.invalid_cells.discard((self.editing.row, self.editing.col))
        self._log("update-edit", row=self.editing.row, col=self.editing.col,
                  buffer=buffer, valid=verdict["valid"],
                  reasons=verdict["reasons"])
        return {"ok": True, "editing": self.editing.to_dict(),
                "valid": verdict["valid"], "reasons": verdict["reasons"]}

    def type_on_active(self, text: Any) -> dict[str, Any]:
        """键盘输入落在活动格：没在编辑就先在活动格开编辑，再写缓冲。"""
        if self.editing is None:
            opened = self.begin_edit(self.active_cell["row"], self.active_cell["col"])
            if not opened.get("ok"):
                return opened
        return self.update_edit(text)

    def _push_undo(self, entry: dict[str, Any]) -> None:
        if self.redo_stack:
            self.redo_stack.clear()
            self.counters["redo_clears"] += 1
        self.undo_stack.append(entry)

    def commit_edit(self, reason: str = "enter") -> dict[str, Any]:
        """提交当前编辑。非法值阻止写入；合法值才落格并产生一个撤销步。"""
        session = self.editing
        if session is None:
            return {"ok": True, "committed": False, "reason": "no-active-edit",
                    "active_cell": _deep_copy(self.active_cell)}
        column = self._column_of(session.col)
        verdict = validate_cell_value(column, session.buffer)
        if not verdict["valid"]:
            # 修复 #2：红框之外还要阻止写入，旧值保留，编辑会话保持打开。
            self.invalid_cells.add((session.row, session.col))
            self.counters["blocked_invalid"] += 1
            self._log("commit-blocked", row=session.row, col=session.col,
                      buffer=session.buffer, reasons=verdict["reasons"])
            return {"ok": True, "committed": False, "blocked": True,
                    "reasons": verdict["reasons"],
                    "cell": cell_ref(session.row, session.col),
                    "kept_value": _deep_copy(session.original),
                    "active_cell": _deep_copy(self.active_cell),
                    "editing": session.to_dict()}
        normalized = verdict["normalized"]
        changed = normalized != session.original
        entry_id = None
        if changed:
            self.seq += 1
            entry_id = f"undo-{self.seq:04d}"
            entry = {"id": entry_id, "kind": "cell-edit",
                     "gesture": f"gesture-{self.gesture_seq:04d}",
                     "row": session.row, "col": session.col,
                     "key": session.key, "row_id": session.row_id,
                     "before": _deep_copy(session.original),
                     "after": _deep_copy(normalized), "reason": reason}
            self._write_value(session.row, session.key, normalized)
            self._push_undo(entry)
            self.counters["cell_writes"] += 1
            self.revision += 1
        self.invalid_cells.discard((session.row, session.col))
        self.editing = None
        self.counters["commits"] += 1
        if reason in ("blur", "tab", "switch"):
            self.counters["commits_on_blur"] += 1
        self._log("commit-edit", row=session.row, col=session.col, reason=reason,
                  changed=changed, value=_deep_copy(normalized), undo_id=entry_id)
        return {"ok": True, "committed": True, "changed": changed,
                "reason": reason, "cell": cell_ref(session.row, session.col),
                "row": session.row, "col": session.col, "key": session.key,
                "saved_value": _deep_copy(normalized),
                "previous_value": _deep_copy(session.original),
                "undo_id": entry_id,
                "active_cell": _deep_copy(self.active_cell)}

    def press_enter(self) -> dict[str, Any]:
        return self.commit_edit(reason="enter")

    def blur(self) -> dict[str, Any]:
        """失焦即提交（修复 #1）。"""
        return self.commit_edit(reason="blur")

    def cancel_edit(self) -> dict[str, Any]:
        if self.editing is None:
            return {"ok": True, "cancelled": False, "reason": "no-active-edit"}
        snapshot = self.editing.to_dict()
        self.invalid_cells.discard((self.editing.row, self.editing.col))
        self.editing = None
        self.counters["cancels"] += 1
        self._log("cancel-edit", ref=snapshot["ref"])
        return {"ok": True, "cancelled": True, "discarded": snapshot["buffer"],
                "cell": snapshot["ref"]}

    def tab(self) -> dict[str, Any]:
        """Tab：先提交当前格（修复 #1），再把活动格右移一列（行尾换行）。"""
        committed = self.commit_edit(reason="tab")
        if committed.get("blocked"):
            return committed
        dims = self.dimensions
        r, c = self.active_cell["row"], self.active_cell["col"]
        next_r, next_c = r, c + 1
        if next_c >= dims["columns"]:
            next_r, next_c = min(r + 1, dims["rows"] - 1), 0
        moved = self._move_active({"row": next_r, "col": next_c}, kind="tab")
        self.counters["tab_moves"] += 1
        self._log("tab-move", to=moved)
        return {"ok": True, "committed": committed, "active_cell": moved}

    def switch_active(self, row: Any, col: Any) -> dict[str, Any]:
        """点击其它行/格：先提交当前编辑（修复 #3），再切换活动格。"""
        resolved = self._resolve(row, col)
        if resolved is None:
            return {"ok": False, "reason": "cell-out-of-range",
                    "active_cell": _deep_copy(self.active_cell)}
        target_r, target_c = resolved[0], resolved[1]
        auto_commit = None
        if self.editing is not None:
            auto_commit = self.commit_edit(reason="switch")
            if auto_commit.get("blocked"):
                return {"ok": False, "reason": "switch-blocked-by-invalid-edit",
                        "auto_commit": auto_commit,
                        "active_cell": _deep_copy(self.active_cell),
                        "invalid_reasons": auto_commit.get("reasons", [])}
        moved = self._move_active({"row": target_r, "col": target_c},
                                  kind="switch")
        self.counters["switch_moves"] += 1
        self._log("switch-active", to=moved,
                  auto_committed=bool(auto_commit and auto_commit.get("changed")))
        return {"ok": True, "auto_commit": auto_commit, "active_cell": moved}

    # -- 粘贴拆分（修复 #4）与单步撤销（修复 #5） -------------------------

    def paste(self, text: Any, *, row: Any = None, col: Any = None) -> dict[str, Any]:
        """从活动格（或指定锚点）按 TSV 矩阵逐格写入；每格一个撤销步。"""
        if row is None or col is None:
            anchor_r, anchor_c = self.active_cell["row"], self.active_cell["col"]
        else:
            resolved = self._resolve(row, col)
            if resolved is None:
                return {"ok": False, "reason": "anchor-out-of-range"}
            anchor_r, anchor_c = resolved[0], resolved[1]
        if self.editing is not None:
            committed = self.commit_edit(reason="switch")
            if committed.get("blocked"):
                return {"ok": False, "reason": "paste-blocked-by-invalid-edit",
                        "commit": committed}
        parsed = parse_clipboard(text)
        matrix = parsed["matrix"]
        self.gesture_seq += 1
        gesture = f"gesture-{self.gesture_seq:04d}"
        writes: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for dr, row_cells in enumerate(matrix):
            for dc, fragment in enumerate(row_cells):
                r, c = anchor_r + dr, anchor_c + dc
                resolved = self._resolve(r, c)
                if resolved is None:
                    skipped.append({"row": r, "col": c, "value": fragment})
                    continue
                r_idx, c_idx, row_id, key = resolved
                column = self._column_of(c_idx)
                verdict = validate_cell_value(column, fragment)
                if not verdict["valid"]:
                    # 粘贴中的非法片段同样阻止写入，并记录在 skipped 里。
                    self.invalid_cells.add((r_idx, c_idx))
                    skipped.append({"row": r_idx, "col": c_idx, "value": fragment,
                                    "reasons": verdict["reasons"]})
                    continue
                normalized = verdict["normalized"]
                before = get_cell(self.grid, r_idx, c_idx)
                if normalized == before:
                    writes.append({"row": r_idx, "col": c_idx, "key": key,
                                   "ref": cell_ref(r_idx, c_idx),
                                   "value": _deep_copy(normalized),
                                   "changed": False, "undo_id": None})
                    continue
                self.seq += 1
                undo_id = f"undo-{self.seq:04d}"
                entry = {"id": undo_id, "kind": "paste-cell", "gesture": gesture,
                         "row": r_idx, "col": c_idx, "key": key, "row_id": row_id,
                         "before": _deep_copy(before), "after": _deep_copy(normalized)}
                self._write_value(r_idx, key, normalized)
                self._push_undo(entry)
                self.counters["cell_writes"] += 1
                writes.append({"row": r_idx, "col": c_idx, "key": key,
                               "ref": cell_ref(r_idx, c_idx),
                               "value": _deep_copy(normalized),
                               "changed": True, "undo_id": undo_id})
        self.counters["paste_operations"] += 1
        self.counters["paste_rows"] += parsed["rows"]
        self.counters["paste_cells_written"] += sum(1 for w in writes if w["changed"])
        self.counters["paste_cells_skipped"] += len(skipped)
        # 粘贴不留下编辑会话（修复 #4：首格不再卡在编辑态）。
        self.editing = None
        self._move_active({"row": anchor_r, "col": anchor_c}, count_move=False)
        self._log("paste", anchor={"row": anchor_r, "col": anchor_c},
                  gesture=gesture, shape=[parsed["rows"], parsed["cols"]],
                  written=len(writes), skipped=len(skipped))
        return {"ok": True, "gesture": gesture,
                "anchor": {"row": anchor_r, "col": anchor_c,
                           "ref": cell_ref(anchor_r, anchor_c)},
                "shape": {"rows": parsed["rows"], "cols": parsed["cols"]},
                "writes": writes, "write_count": len(writes),
                "changed_count": sum(1 for w in writes if w["changed"]),
                "skipped": skipped, "skip_count": len(skipped),
                "editing_open": False,
                "undo_entries_added": sum(1 for w in writes if w["changed"]),
                "active_cell": _deep_copy(self.active_cell)}

    # -- 撤销 / 重做（修复 #5：单步） -------------------------------------

    def undo(self) -> dict[str, Any]:
        if not self.undo_stack:
            self.counters["undo_noops"] += 1
            return {"ok": True, "undone": False, "reason": "undo-stack-empty",
                    "stack_size": 0, "active_cell": _deep_copy(self.active_cell)}
        entry = self.undo_stack.pop()
        r, key = entry["row"], entry["key"]
        self._write_value(r, key, entry["before"])
        self.redo_stack.append(entry)
        self.active_cell = {"row": r, "col": entry["col"]}
        self.invalid_cells.discard((r, entry["col"]))
        self.counters["undo_performed"] += 1
        self.revision += 1
        self._log("undo", undo_id=entry["id"], ref=cell_ref(r, entry["col"]),
                  kind=entry["kind"])
        return {"ok": True, "undone": True, "undo_id": entry["id"],
                "kind": entry["kind"], "gesture": entry.get("gesture"),
                "cell": cell_ref(r, entry["col"]), "row": r, "col": entry["col"],
                "restored_value": _deep_copy(entry["before"]),
                "stack_size": len(self.undo_stack),
                "redo_size": len(self.redo_stack),
                "active_cell": _deep_copy(self.active_cell)}

    def redo(self) -> dict[str, Any]:
        if not self.redo_stack:
            self.counters["redo_noops"] += 1
            return {"ok": True, "redone": False,
                    "reason": "redo-stack-empty-after-new-branch",
                    "redo_size": 0, "active_cell": _deep_copy(self.active_cell)}
        entry = self.redo_stack.pop()
        r, key = entry["row"], entry["key"]
        self._write_value(r, key, entry["after"])
        self.undo_stack.append(entry)
        self.active_cell = {"row": r, "col": entry["col"]}
        self.counters["redo_performed"] += 1
        self.revision += 1
        self._log("redo", undo_id=entry["id"], ref=cell_ref(r, entry["col"]),
                  kind=entry["kind"])
        return {"ok": True, "redone": True, "undo_id": entry["id"],
                "kind": entry["kind"], "gesture": entry.get("gesture"),
                "cell": cell_ref(r, entry["col"]), "row": r, "col": entry["col"],
                "restored_value": _deep_copy(entry["after"]),
                "stack_size": len(self.undo_stack),
                "redo_size": len(self.redo_stack),
                "active_cell": _deep_copy(self.active_cell)}

    # -- 视图 -------------------------------------------------------------

    def editing_view(self) -> dict[str, Any] | None:
        return self.editing.to_dict() if self.editing is not None else None

    def values_view(self) -> dict[str, Any]:
        return {_to_str(row.get("id")): _deep_copy(_as_mapping(row.get("values")))
                for row in self.grid["rows"]}

    def stack_view(self) -> list[dict[str, Any]]:
        return _deep_copy(self.undo_stack)

    def redo_view(self) -> list[dict[str, Any]]:
        return _deep_copy(self.redo_stack)


# ---------------------------------------------------------------------------
# HTML 渲染
# ---------------------------------------------------------------------------

def _render_cell(eng: CellGrid, r: int, c: int, column: Mapping[str, Any],
                 value: Any) -> str:
    classes = ["ced-cell"]
    if eng.active_cell == {"row": r, "col": c}:
        classes.append("ced-cell-active")
    if eng.editing is not None and eng.editing.row == r and eng.editing.col == c:
        classes.append("ced-cell-editing")
        shown = eng.editing.buffer
    else:
        shown = _to_edit_text(value)
    invalid = (r, c) in eng.invalid_cells or (
        eng.editing is not None and eng.editing.row == r and eng.editing.col == c
        and bool(eng.editing.invalid_reasons))
    if invalid:
        classes.append("ced-cell-invalid")
    row_id = _to_str(eng.grid["rows"][r].get("id"))
    key = _to_str(column.get("key"))
    style = ""
    if invalid:
        style = f' style="border:2px solid {INVALID_BORDER};"'
    return (f'<td class="{" ".join(classes)}" data-row="{r}" data-col="{c}" '
            f'data-key="{html.escape(key, quote=True)}" '
            f'data-row-id="{html.escape(row_id, quote=True)}" '
            f'data-type="{html.escape(_to_str(column.get("type")), quote=True)}"'
            f'{style}>{html.escape(shown, quote=False)}</td>')


def render_grid(grid_or_engine: Any) -> str:
    """把表格（或引擎）渲染为 HTML：活动格/编辑格/红框非法格都有明确标记。"""
    eng = grid_or_engine if isinstance(grid_or_engine, CellGrid) else CellGrid(
        grid_or_engine if isinstance(grid_or_engine, Mapping) else new_grid())
    grid = eng.grid
    columns = grid.get("columns", [])
    head = "".join(
        f'<th style="min-width:{_to_int(c.get("width"), 140)}px">'
        f'{html.escape(_to_str(c.get("title")), quote=False)}</th>'
        for c in columns)
    body_rows: list[str] = []
    for r, row in enumerate(grid.get("rows", [])):
        values = _as_mapping(row.get("values"))
        cells = "".join(
            _render_cell(eng, r, c, column, values.get(_to_str(column.get("key")), ""))
            for c, column in enumerate(columns))
        body_rows.append(
            f'<tr id="{html.escape(_to_str(row.get("id")), quote=True)}" '
            f'data-row="{r}">{cells}</tr>')
    style = (
        "<style>.ced-grid{max-width:" + str(GRID_MAX_WIDTH) + "px;margin:0 auto;"
        "font-size:14px;border-collapse:collapse;}"
        ".ced-grid th,.ced-grid td{border:1px solid #c3ccd9;padding:"
        + str(CELL_PADDING) + "px;}"
        ".ced-cell-active{outline:2px solid " + ACTIVE_OUTLINE + ";outline-offset:-2px;}"
        ".ced-cell-editing{background:#f4f8ff;}"
        ".ced-cell-invalid{border:2px solid " + INVALID_BORDER + "!important;}"
        "</style>"
    )
    dims = grid_dimensions(grid)
    return (
        f'<div class="ced-grid" data-schema="{html.escape(SCHEMA, quote=True)}" '
        f'data-rows="{dims["rows"]}" data-cols="{dims["columns"]}">\n'
        f'{style}\n<table>\n<thead><tr>{head}</tr></thead>\n'
        f'<tbody>\n' + "\n".join(body_rows) + '\n</tbody>\n</table>\n</div>'
    )


# ---------------------------------------------------------------------------
# 旧实现缺陷的确定性复现（只用于 scenario 里的 legacy 对照证据）
# ---------------------------------------------------------------------------

class _LegacyBlurEditor:
    """旧版：只有回车提交；Tab/失焦直接丢弃编辑缓冲。"""

    def __init__(self, rows: int = 4, cols: int = 4) -> None:
        self.values: dict[tuple[int, int], str] = {}
        self.active = (0, 0)
        self.buffer: str | None = None
        self.rows = rows
        self.cols = cols

    def begin_edit(self, r: int, c: int) -> None:
        self.active = (r, c)
        self.buffer = ""

    def type_text(self, text: str) -> None:
        if self.buffer is not None:
            self.buffer = text

    def press_enter(self) -> None:
        if self.buffer is not None:
            self.values[self.active] = self.buffer
            self.buffer = None

    def blur(self) -> None:
        self.buffer = None  # 丢内容

    def tab(self) -> None:
        self.buffer = None  # 丢内容
        r, c = self.active
        self.active = (r, c + 1) if c + 1 < self.cols else (min(r + 1, self.rows - 1), 0)


class _LegacyValidationEditor:
    """旧版：校验只负责画红框，回车无论合法与否都写入。"""

    def __init__(self, grid: Mapping[str, Any]) -> None:
        self.grid = _deep_copy(grid)
        self.invalid: set[tuple[int, int]] = set()

    def commit(self, r: int, c: int, text: str) -> dict[str, Any]:
        column = self.grid["columns"][c]
        verdict = validate_cell_value(column, text)
        if not verdict["valid"]:
            self.invalid.add((r, c))  # 只画红框
        self.grid["rows"][r]["values"][column["key"]] = text  # 仍然写入
        return {"valid": verdict["valid"], "reasons": verdict["reasons"],
                "written": True}


class _LegacySwitchEditor:
    """旧版：点击其它行直接切走，正在编辑的缓冲被静默丢弃。"""

    def __init__(self, grid: Mapping[str, Any]) -> None:
        self.grid = _deep_copy(grid)
        self.active = (0, 0)
        self.buffer: str | None = None

    def begin_edit(self, r: int, c: int) -> None:
        self.active = (r, c)
        self.buffer = ""

    def type_text(self, text: str) -> None:
        self.buffer = text

    def switch_active(self, r: int, c: int) -> dict[str, Any]:
        dropped = self.buffer
        self.buffer = None
        self.active = (r, c)
        return {"dropped": dropped, "saved": False}


class _LegacyPasteEditor:
    """旧版：不拆行列，整段塞进锚点格并让首格进入编辑态；撤销整批一层。"""

    def __init__(self, grid: Mapping[str, Any]) -> None:
        self.grid = _deep_copy(grid)
        self.editing: tuple[int, int] | None = None
        # 每个手势只有一个撤销层，层里记录该手势意图覆盖的全部单元格范围。
        self.undo_layers: list[dict[str, Any]] = []

    def paste(self, anchor: tuple[int, int], text: str) -> dict[str, Any]:
        r, c = anchor
        self.editing = anchor  # 首格卡在编辑态
        key = self.grid["columns"][c]["key"]
        before = self.grid["rows"][r]["values"].get(key, "")
        self.grid["rows"][r]["values"][key] = text  # 整段塞进一个格子
        parsed = parse_clipboard(text)
        intended = [(r + dr, c + dc) for dr in range(parsed["rows"])
                    for dc in range(parsed["cols"])]
        # 整批粘贴只压一层，层的粒度是整个手势（6 格），不是单格。
        self.undo_layers.append({"anchor": (r, c, key, before),
                                 "cells": len(intended)})
        return {"cells_touched": 1, "editing_open": True,
                "gesture_cells": len(intended)}

    def undo(self) -> int:
        if not self.undo_layers:
            return 0
        layer = self.undo_layers.pop()
        r, c, key, before = layer["anchor"]
        self.grid["rows"][r]["values"][key] = before
        return layer["cells"]  # 一次撤销回退整批手势的范围


class _LegacyActiveEditor:
    """旧版：忽略活动单元格，任何编辑都落到固定的首格 (0,0)。"""

    def __init__(self, grid: Mapping[str, Any]) -> None:
        self.grid = _deep_copy(grid)
        self.active = (0, 0)
        self.editing: tuple[int, int] | None = None

    def set_active(self, r: int, c: int) -> None:
        self.active = (r, c)  # 记了但不用

    def type_text(self, text: str) -> tuple[int, int]:
        target = (0, 0)
        self.editing = target
        key = self.grid["columns"][0]["key"]
        self.grid["rows"][0]["values"][key] = text
        return target


# ---------------------------------------------------------------------------
# 六个场景
# ---------------------------------------------------------------------------

def scenario_blur_save(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    eng = CellGrid(new_grid())
    # Tab 跳格：上一格必须先保存。
    begin = eng.begin_edit(0, 0)
    eng.update_edit("需求梳理-v2")
    tab = eng.tab()
    saved_after_tab = eng.get_value(0, 0)
    active_after_tab = dict(eng.active_cell)
    # 纯失焦（点击表格空白处）同样保存。
    eng.begin_edit(1, 0)
    eng.update_edit("原型设计-v2")
    blur = eng.blur()
    saved_after_blur = eng.get_value(1, 0)
    # 回车保存对照。
    eng.begin_edit(2, 0)
    eng.update_edit("开发联调-v2")
    enter = eng.press_enter()
    # 无变化提交不产生撤销步。
    eng.begin_edit(3, 0)
    noop = eng.commit_edit("enter")

    legacy = _LegacyBlurEditor()
    legacy.begin_edit(0, 0)
    legacy.type_text("旧版Tab会丢")
    legacy.tab()
    legacy_value_after_tab = legacy.values.get((0, 0), "")
    legacy.begin_edit(1, 1)
    legacy.type_text("旧版失焦会丢")
    legacy.blur()
    legacy_value_after_blur = legacy.values.get((1, 1), "")
    legacy.begin_edit(2, 2)
    legacy.type_text("旧版回车保留")
    legacy.press_enter()
    legacy_value_after_enter = legacy.values.get((2, 2), "")

    checks = _checks([
        ("Tab 后上一格值已保存", saved_after_tab == "需求梳理-v2", saved_after_tab),
        ("Tab 后活动格右移一列", active_after_tab == {"row": 0, "col": 1},
         str(active_after_tab)),
        ("失焦提交保存编辑内容", saved_after_blur == "原型设计-v2", saved_after_blur),
        ("失焦后编辑会话关闭", eng.editing is None, str(eng.editing)),
        ("回车提交照常工作", enter.get("committed") is True
         and eng.get_value(2, 0) == "开发联调-v2", str(enter)),
        ("无变化提交不产生撤销步", noop.get("changed") is False
         and noop.get("undo_id") is None, str(noop)),
        ("旧版 Tab 丢失上一格内容", legacy_value_after_tab == "",
         legacy_value_after_tab),
        ("旧版失焦丢失编辑内容", legacy_value_after_blur == "",
         legacy_value_after_blur),
        ("旧版只有回车能保留内容", legacy_value_after_enter == "旧版回车保留",
         legacy_value_after_enter),
    ])
    return {
        "ok": True, "requirement_id": "blur-save",
        "title": REQUIREMENTS[0]["title"], "fix_verified": _all_checks_ok(checks),
        "legacy": {
            "policy": "commit-only-on-enter",
            "value_after_tab": legacy_value_after_tab,
            "value_after_blur": legacy_value_after_blur,
            "value_after_enter": legacy_value_after_enter,
            "symptom": "按 Tab/失焦跳格，上一格输入的内容没有保存。",
        },
        "fixed": {
            "policy": "commit-on-blur-including-tab",
            "tab_probe": {"saved_value": saved_after_tab,
                          "active_cell": active_after_tab,
                          "undo_id": tab["committed"].get("undo_id")},
            "blur_probe": {"saved_value": saved_after_blur,
                           "undo_id": blur.get("undo_id")},
            "enter_probe": {"saved_value": eng.get_value(2, 0),
                            "undo_id": enter.get("undo_id")},
            "commits_on_blur": eng.counters["commits_on_blur"],
        },
        "checks": checks,
    }


def scenario_validate_block(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    eng = CellGrid(new_grid())
    original_due = eng.get_value(1, 2)  # r2 截止日期 2026-12-15
    begin = eng.begin_edit(1, 2)
    live = eng.update_edit(BAD_DATE_TEXT)  # 实时红框
    red_flag = (1, 2) in eng.invalid_cells
    blocked = eng.press_enter()             # 回车必须阻止写入
    value_after_block = eng.get_value(1, 2)
    stack_after_block = len(eng.undo_stack)
    still_editing = eng.editing is not None
    eng.update_edit(GOOD_DATE_TEXT)
    saved = eng.press_enter()
    value_after_save = eng.get_value(1, 2)

    # 数字列非法输入探针。
    eng.begin_edit(0, 3)
    eng.update_edit("abc")
    number_blocked = eng.press_enter()
    number_value = eng.get_value(0, 3)
    eng.cancel_edit()

    # 必填列清空探针。
    eng.begin_edit(0, 0)
    eng.update_edit("   ")
    required_blocked = eng.press_enter()
    required_value = eng.get_value(0, 0)
    eng.cancel_edit()

    legacy = _LegacyValidationEditor(new_grid())
    legacy_result = legacy.commit(1, 2, BAD_DATE_TEXT)
    legacy_value = legacy.grid["rows"][1]["values"]["due"]

    checks = _checks([
        ("非法日期实时校验失败并标红", live.get("valid") is False
         and live.get("reasons") == ["invalid-date"] and red_flag, str(live)),
        ("非法日期回车被阻止写入", blocked.get("blocked") is True
         and blocked.get("reasons") == ["invalid-date"], str(blocked)),
        ("阻止后旧值保留", value_after_block == original_due, str(value_after_block)),
        ("阻止写入不进撤销栈", stack_after_block == 0, f"stack={stack_after_block}"),
        ("阻止后编辑会话保持打开", still_editing, str(eng.editing)),
        ("合法日期可以正常写入", value_after_save == GOOD_DATE_TEXT
         and saved.get("committed") is True, value_after_save),
        ("数字列非法输入同样阻止", number_blocked.get("blocked") is True
         and number_value == 4, str(number_blocked)),
        ("必填列空值被阻止", required_blocked.get("blocked") is True
         and required_value == "需求梳理", str(required_blocked)),
        ("旧版红框之外仍然写入非法日期", legacy_result["valid"] is False
         and legacy_value == BAD_DATE_TEXT, legacy_value),
    ])
    return {
        "ok": True, "requirement_id": "validate-block",
        "title": REQUIREMENTS[1]["title"], "fix_verified": _all_checks_ok(checks),
        "legacy": {
            "policy": "validation-marks-red-but-write-proceeds",
            "red_flag": (1, 2) in legacy.invalid,
            "value_after_enter": legacy_value,
            "symptom": "单元格显示红框，但按回车后非法日期仍然写进了数据。",
        },
        "fixed": {
            "policy": "invalid-commit-blocked-keeps-old-value",
            "invalid_probe": {"input": BAD_DATE_TEXT,
                              "reasons": blocked.get("reasons"),
                              "kept_value": blocked.get("kept_value"),
                              "red_flag": red_flag,
                              "undo_stack_after_attempt": stack_after_block},
            "valid_probe": {"input": GOOD_DATE_TEXT,
                            "saved_value": value_after_save,
                            "undo_id": saved.get("undo_id")},
            "number_blocked": number_blocked.get("reasons"),
            "required_blocked": required_blocked.get("reasons"),
            "blocked_attempts": eng.counters["blocked_invalid"],
        },
        "checks": checks,
    }


def scenario_switch_commit(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    eng = CellGrid(new_grid())
    eng.begin_edit(2, 1)
    eng.update_edit("丙改负责人")
    switch = eng.switch_active(3, 0)  # 点击第 4 行第一格
    saved_value = eng.get_value(2, 1)
    active_after_switch = dict(eng.active_cell)
    auto_log = next((e for e in eng.action_log if e["action"] == "commit-edit"
                     and e.get("reason") == "switch"), None)

    # 非法编辑未处理时拒绝切换。
    eng.begin_edit(1, 2)
    eng.update_edit(BAD_DATE_TEXT)
    refused = eng.switch_active(0, 0)
    active_after_refuse = dict(eng.active_cell)
    eng.cancel_edit()
    eng.set_active(0, 0)

    legacy = _LegacySwitchEditor(new_grid())
    legacy.begin_edit(2, 1)
    legacy.type_text("旧版切换丢失")
    legacy_switch = legacy.switch_active(3, 0)
    legacy_value = legacy.grid["rows"][2]["values"].get("owner", "丙")

    checks = _checks([
        ("切换前自动提交当前编辑", switch.get("auto_commit") is not None
         and switch["auto_commit"].get("committed") is True, str(switch)),
        ("自动提交的内容已落格", saved_value == "丙改负责人", saved_value),
        ("活动格切换到点击位置", active_after_switch == {"row": 3, "col": 0},
         str(active_after_switch)),
        ("动作日志记录 switch 自动提交", auto_log is not None
         and auto_log.get("changed") is True, str(auto_log)),
        ("非法编辑未处理时拒绝切换", refused.get("ok") is False
         and refused.get("reason") == "switch-blocked-by-invalid-edit", str(refused)),
        ("拒绝切换时活动格留在原处", active_after_refuse == {"row": 1, "col": 2},
         str(active_after_refuse)),
        ("旧版切换静默丢弃编辑内容", legacy_switch["saved"] is False
         and legacy_switch["dropped"] == "旧版切换丢失"
         and legacy_value == "丙", str(legacy_switch)),
    ])
    return {
        "ok": True, "requirement_id": "switch-commit",
        "title": REQUIREMENTS[2]["title"], "fix_verified": _all_checks_ok(checks),
        "legacy": {
            "policy": "switch-drops-edit-buffer",
            "switch_result": legacy_switch,
            "value_after_switch": legacy_value,
            "symptom": "编辑到一半点击另一行，当前编辑内容丢失且没有任何提示。",
        },
        "fixed": {
            "policy": "commit-before-switch-refuse-on-invalid",
            "switch_probe": {"saved_value": saved_value,
                             "active_cell": active_after_switch,
                             "auto_commit_undo_id":
                                 switch["auto_commit"].get("undo_id")},
            "refuse_probe": {"reason": refused.get("reason"),
                             "active_cell": active_after_refuse,
                             "reasons": refused.get("invalid_reasons")},
            "switch_moves": eng.counters["switch_moves"],
        },
        "checks": checks,
    }


def scenario_paste_split(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    eng = CellGrid(new_grid())
    eng.set_active(3, 0)  # 锚点 = 活动格 R4C1
    paste = eng.paste(CANONICAL_PASTE_TEXT)
    matrix = parse_clipboard(CANONICAL_PASTE_TEXT)
    # 逐格核验六个落点。
    expected = [
        (3, 0, "回归测试"), (3, 1, "戊"),
        (4, 0, "文档整理"), (4, 1, "己"),
        (5, 0, "发布准备"), (5, 1, "庚"),
    ]
    landed = all(eng.get_value(r, c) == v for r, c, v in expected)
    refs = [w["ref"] for w in paste["writes"]]

    # 单格粘贴（无制表符/换行）只写一格。
    single = eng.paste("单行单列", row=0, col=1)
    single_shape = (single["shape"]["rows"], single["shape"]["cols"])

    # 越界粘贴：超出表格的部分计入 skipped，不崩。
    overflow = eng.paste("a\tb\tc\nd\te\tf", row=4, col=2)

    # 非法片段探针：日期列里的非法文本被拦截。
    invalid_probe = eng.paste(BAD_DATE_TEXT, row=0, col=2)

    legacy = _LegacyPasteEditor(new_grid())
    legacy.paste((3, 0), CANONICAL_PASTE_TEXT)
    legacy_anchor_value = legacy.grid["rows"][3]["values"]["task"]
    legacy_other = legacy.grid["rows"][4]["values"].get("task", "")

    checks = _checks([
        ("剪贴板拆成 3 行 2 列矩阵", matrix["rows"] == 3 and matrix["cols"] == 2,
         f"{matrix['rows']}x{matrix['cols']}"),
        ("六个片段逐格写入正确位置", landed, str(eng.values_view())),
        ("粘贴后没有单元格卡在编辑态", paste.get("editing_open") is False
         and eng.editing is None, str(eng.editing)),
        ("粘贴锚点就是活动格", paste["anchor"] == {"row": 3, "col": 0,
         "ref": "R4C1"}, str(paste["anchor"])),
        ("单格粘贴矩阵为 1x1", single_shape == (1, 1), str(single_shape)),
        ("越界片段计入 skipped", overflow["skip_count"] >= 1,
         f"skipped={overflow['skip_count']}"),
        ("非法日期片段被拦截", invalid_probe["skipped"][0]["reasons"] ==
         ["invalid-date"] and eng.get_value(0, 2) == "2026-12-10",
         str(invalid_probe["skipped"])),
        ("旧版整段文本塞进锚点一个格子",
         legacy_anchor_value == CANONICAL_PASTE_TEXT and legacy_other == "",
         legacy_anchor_value[:20]),
        ("旧版首格进入编辑态", legacy.editing == (3, 0), str(legacy.editing)),
    ])
    return {
        "ok": True, "requirement_id": "paste-split",
        "title": REQUIREMENTS[3]["title"], "fix_verified": _all_checks_ok(checks),
        "legacy": {
            "policy": "paste-whole-raw-text-into-anchor-cell",
            "anchor_value": legacy_anchor_value,
            "anchor_in_edit_mode": legacy.editing == (3, 0),
            "cells_touched": 1,
            "symptom": "批量粘贴十行只有第一行进入编辑态，其余被当成文本塞进一个格子。",
        },
        "fixed": {
            "policy": "tsv-split-rows-cols-from-active-anchor",
            "matrix_shape": [matrix["rows"], matrix["cols"]],
            "anchor": paste["anchor"],
            "writes": paste["writes"],
            "write_refs": refs,
            "changed_count": paste["changed_count"],
            "editing_open": paste["editing_open"],
            "single_cell_probe": {"shape": list(single_shape),
                                  "value": eng.get_value(0, 1)},
            "overflow_probe": {"skipped": overflow["skip_count"]},
            "invalid_fragment_probe": invalid_probe["skipped"],
        },
        "checks": checks,
    }


def scenario_undo_step(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    eng = CellGrid(new_grid())
    eng.set_active(3, 0)
    # 记录粘贴前各目标格的原始值，撤销应精确回到这些值（含 r4 的“验收上线”）。
    paste_targets = [
        (3, 0), (3, 1), (4, 0), (4, 1), (5, 0), (5, 1)]
    baseline = {(r, c): eng.get_value(r, c) for r, c in paste_targets}
    paste = eng.paste(CANONICAL_PASTE_TEXT)  # 6 个撤销步
    stack_after_paste = len(eng.undo_stack)
    first_undo = eng.undo()  # 只回退最后一格 R6C2“庚”
    last_cell_after_first_undo = eng.get_value(5, 1)
    other_cells_intact = eng.get_value(5, 0) == "发布准备" and \
        eng.get_value(3, 0) == "回归测试"
    # 连续撤销直到把粘贴全部撤完。
    undo_results = [first_undo]
    for _ in range(5):
        undo_results.append(eng.undo())
    expected_cells = paste_targets
    all_paste_reverted = all(
        eng.get_value(r, c) == baseline[(r, c)] for r, c in expected_cells)
    stack_empty_after_revert = len(eng.undo_stack) == 0
    # 重做一步后新编辑清空重做栈（新分支语义）。
    redo_one = eng.redo()
    redo_size_before = len(eng.redo_stack)
    redone_cell = (redo_one.get("row"), redo_one.get("col"))
    eng.begin_edit(0, 3)
    eng.update_edit("9")
    new_edit = eng.commit_edit("enter")
    redo_cleared = len(eng.redo_stack) == 0 and redo_size_before > 0
    # 普通编辑也是单步：两次编辑两次撤销。
    eng.begin_edit(0, 1)
    eng.update_edit("甲一")
    eng.commit_edit("enter")
    eng.begin_edit(1, 1)
    eng.update_edit("乙二")
    eng.commit_edit("enter")
    undo_a = eng.undo()
    undo_b = eng.undo()

    legacy = _LegacyPasteEditor(new_grid())
    legacy.paste((3, 0), CANONICAL_PASTE_TEXT)
    legacy_reverted = legacy.undo()
    legacy_anchor_restored = legacy.grid["rows"][3]["values"].get("task", "") == "验收上线"

    checks = _checks([
        ("粘贴 6 格产生 6 个撤销步", stack_after_paste == 6
         and paste["undo_entries_added"] == 6, f"stack={stack_after_paste}"),
        ("一次撤销只回退最后一格", first_undo.get("cell") == "R6C2"
         and last_cell_after_first_undo in ("", None), str(first_undo)),
        ("单步撤销不影响其它粘贴格", other_cells_intact,
         f"{eng.get_value(5, 0)}/{eng.get_value(3, 0)}"),
        ("六次撤销精确回到粘贴前各格原值", all_paste_reverted
         and stack_empty_after_revert and all(
            u.get("undone") for u in undo_results), str(eng.values_view())),
        ("重做按 LIFO 恢复最先撤销的格且新编辑清空重做栈",
         redone_cell == (3, 0) and redo_cleared and new_edit.get("committed"),
         f"redone={redone_cell} redo_before={redo_size_before}"),
        ("普通编辑逐格单步撤销", undo_a["cell"] == "R2C2"
         and undo_b["cell"] == "R1C2", f"{undo_a['cell']}/{undo_b['cell']}"),
        ("旧版一次撤销按整批手势回退", legacy_reverted == 6
         and legacy_anchor_restored, str(legacy_reverted)),
    ])
    return {
        "ok": True, "requirement_id": "undo-step",
        "title": REQUIREMENTS[4]["title"], "fix_verified": _all_checks_ok(checks),
        "legacy": {
            "policy": "one-undo-layer-per-paste-gesture",
            "cells_reverted_by_single_undo": legacy_reverted,
            "symptom": "撤销一次，回退的是整批粘贴而不是最后一次编辑。",
        },
        "fixed": {
            "policy": "one-undo-entry-per-cell-value-change",
            "stack_after_paste": stack_after_paste,
            "first_undo": {"cell": first_undo.get("cell"),
                           "restored_value": first_undo.get("restored_value"),
                           "kind": first_undo.get("kind")},
            "undo_sequence_cells": [u.get("cell") for u in undo_results],
            "redo_then_new_branch": {"redo_size_before_new_edit": redo_size_before,
                                     "redone_cell": list(redone_cell),
                                     "redo_cleared": redo_cleared},
            "edit_undo_probe": {"first": undo_a["cell"], "second": undo_b["cell"]},
            "undo_performed": eng.counters["undo_performed"],
        },
        "checks": checks,
    }


def scenario_active_cell(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    eng = CellGrid(new_grid())
    eng.set_active(2, 3)  # 选中 R3C4
    typed = eng.type_on_active("8")  # 键盘输入落在活动格
    typed_cell = (eng.editing.row, eng.editing.col) if eng.editing else None
    eng.commit_edit("enter")
    value_at_active = eng.get_value(2, 3)
    value_at_origin = eng.get_value(0, 0)

    # 粘贴锚点跟随活动格。
    eng.set_active(4, 1)
    paste = eng.paste("锚点测试")
    paste_anchor = (paste["anchor"]["row"], paste["anchor"]["col"])
    anchor_value = eng.get_value(4, 1)

    # 全局同时只有一个编辑会话：在别处双击会先提交旧会话。
    eng.begin_edit(0, 0)
    eng.update_edit("新任务")
    eng.begin_edit(1, 1)
    sessions_open = 1 if eng.editing is not None else 0
    second_session_cell = (eng.editing.row, eng.editing.col) if eng.editing else None
    first_saved = eng.get_value(0, 0)
    eng.cancel_edit()

    legacy = _LegacyActiveEditor(new_grid())
    legacy.set_active(2, 3)
    legacy_target = legacy.type_text("旧版无视活动格")
    legacy_origin_value = legacy.grid["rows"][0]["values"]["task"]
    legacy_target_value = legacy.grid["rows"][2]["values"].get("hours", 12)

    checks = _checks([
        ("键盘输入落在活动格 R3C4", typed_cell == (2, 3)
         and typed.get("ok") is True, str(typed_cell)),
        ("活动格提交后值正确", value_at_active == 8 and value_at_origin == "需求梳理",
         f"{value_at_active}/{value_at_origin}"),
        ("粘贴锚点跟随活动格", paste_anchor == (4, 1)
         and anchor_value == "锚点测试", str(paste_anchor)),
        ("同时只有一个编辑会话", sessions_open == 1
         and second_session_cell == (1, 1), str(second_session_cell)),
        ("新双击先提交旧编辑会话", first_saved == "新任务", first_saved),
        ("旧版无视活动格固定写首格", legacy_target == (0, 0)
         and legacy_origin_value == "旧版无视活动格"
         and legacy_target_value == 12, str(legacy_target)),
    ])
    return {
        "ok": True, "requirement_id": "active-cell",
        "title": REQUIREMENTS[5]["title"], "fix_verified": _all_checks_ok(checks),
        "legacy": {
            "policy": "edit-always-targets-first-cell",
            "typed_target": list(legacy_target),
            "origin_value": legacy_origin_value,
            "symptom": "编辑不跟随选中格，输入与粘贴锚点错乱。",
        },
        "fixed": {
            "policy": "single-active-cell-single-edit-session",
            "keyboard_probe": {"active_cell": {"row": 2, "col": 3},
                               "typed_cell": list(typed_cell),
                               "saved_value": value_at_active},
            "paste_anchor_probe": {"anchor": list(paste_anchor),
                                   "value": anchor_value},
            "session_probe": {"sessions_open": sessions_open,
                              "first_session_committed": first_saved},
            "active_moves": eng.counters["active_moves"],
        },
        "checks": checks,
    }


SCENARIO_FUNCTIONS = {
    "ced_blur_save": scenario_blur_save,
    "ced_validate_block": scenario_validate_block,
    "ced_switch_commit": scenario_switch_commit,
    "ced_paste_split": scenario_paste_split,
    "ced_undo_step": scenario_undo_step,
    "ced_active_cell": scenario_active_cell,
}


def ced_blur_save(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("ced_blur_save", scenario_blur_save, args, kwargs)


def ced_validate_block(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("ced_validate_block", scenario_validate_block, args, kwargs)


def ced_switch_commit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("ced_switch_commit", scenario_switch_commit, args, kwargs)


def ced_paste_split(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("ced_paste_split", scenario_paste_split, args, kwargs)


def ced_undo_step(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("ced_undo_step", scenario_undo_step, args, kwargs)


def ced_active_cell(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("ced_active_cell", scenario_active_cell, args, kwargs)


# ---------------------------------------------------------------------------
# Canonical 事件脚本（一次会话贯穿六项修复）
# ---------------------------------------------------------------------------

CANONICAL_SCRIPT: list[dict[str, Any]] = [
    {"op": "init", "mode": "canonical"},
    {"op": "begin_edit", "row": 0, "col": 0},
    {"op": "edit_text", "text": "需求梳理-v2"},
    {"op": "tab"},                                       # 失焦保存 + 活动格右移
    {"op": "begin_edit", "row": 1, "col": 2},
    {"op": "edit_text", "text": BAD_DATE_TEXT},          # 非法日期红框
    {"op": "commit"},                                    # 阻止写入
    {"op": "edit_text", "text": GOOD_DATE_TEXT},         # 改合法
    {"op": "commit"},                                    # 正常写入
    {"op": "begin_edit", "row": 2, "col": 1},
    {"op": "edit_text", "text": "丙改负责人"},
    {"op": "switch_active", "row": 3, "col": 0},         # 先提交再切换
    {"op": "paste", "text": CANONICAL_PASTE_TEXT},       # 3x2 -> 6 个撤销步
    {"op": "undo"},                                      # 单步：只回退 R6C2
    {"op": "undo"},                                      # 再回退 R6C1
    {"op": "redo"},                                      # 重做 R6C1
    {"op": "set_active", "row": 0, "col": 3},
    {"op": "type_on_active", "text": "5"},              # 编辑按活动单元格
    {"op": "commit"},
    {"op": "begin_edit", "row": 0, "col": 1},
    {"op": "edit_text", "text": "甲改"},
    {"op": "blur"},                                      # 失焦保存
    {"op": "undo"},                                      # 撤销最后一次编辑
    {"op": "undo"},                                      # 再撤销工时编辑
]


def _dispatch_event(eng: CellGrid, event: Mapping[str, Any],
                    index: int) -> dict[str, Any]:
    op = _to_str(event.get("op"), "unknown")
    if op == "init":
        if event.get("mode") == "canonical":
            eng.set_grid(new_grid(), active={"row": 0, "col": 0})
        else:
            eng.set_grid(new_grid(
                [make_column("c1", "C1")],
                [make_row("r1", {})], grid_id="ced-grid-blank"),
                active={"row": 0, "col": 0})
        return {"ok": True, "detail": f"init mode={event.get('mode', 'blank')}"}
    if op == "begin_edit":
        result = eng.begin_edit(event.get("row"), event.get("col"))
        return {"ok": bool(result.get("ok")),
                "detail": f"begin_edit -> {result.get('editing', {}).get('ref')}",
                "summary": {"editing": result.get("editing")}}
    if op == "edit_text":
        result = eng.update_edit(event.get("text", ""))
        return {"ok": bool(result.get("ok")),
                "detail": f"buffer={result.get('editing', {}).get('buffer')!r} "
                          f"valid={result.get('valid')}",
                "summary": {"valid": result.get("valid"),
                            "reasons": result.get("reasons")}}
    if op == "type_on_active":
        result = eng.type_on_active(event.get("text", ""))
        return {"ok": bool(result.get("ok")),
                "detail": f"type_on_active {event.get('text')!r}",
                "summary": {"valid": result.get("valid")}}
    if op in ("commit", "enter"):
        result = eng.commit_edit("enter")
        return {"ok": bool(result.get("ok")),
                "detail": f"commit blocked={result.get('blocked')} "
                          f"changed={result.get('changed')}",
                "summary": {"blocked": result.get("blocked"),
                            "committed": result.get("committed"),
                            "undo_id": result.get("undo_id")}}
    if op == "blur":
        result = eng.blur()
        return {"ok": bool(result.get("ok")),
                "detail": f"blur committed={result.get('committed')}",
                "summary": {"committed": result.get("committed"),
                            "undo_id": result.get("undo_id")}}
    if op == "tab":
        result = eng.tab()
        return {"ok": bool(result.get("ok")),
                "detail": f"tab -> {result.get('active_cell')}",
                "summary": {"active_cell": result.get("active_cell")}}
    if op == "cancel":
        result = eng.cancel_edit()
        return {"ok": True, "detail": f"cancel {result.get('cell')}"}
    if op == "switch_active":
        result = eng.switch_active(event.get("row"), event.get("col"))
        return {"ok": bool(result.get("ok")),
                "detail": f"switch -> {result.get('active_cell')} "
                          f"refused={result.get('reason')}",
                "summary": {"active_cell": result.get("active_cell"),
                            "reason": result.get("reason")}}
    if op == "set_active":
        result = eng.set_active(event.get("row"), event.get("col"))
        return {"ok": bool(result.get("ok")),
                "detail": f"set_active -> {result.get('active_cell')}"}
    if op == "paste":
        result = eng.paste(event.get("text", ""))
        return {"ok": bool(result.get("ok")),
                "detail": f"paste shape={result.get('shape')} "
                          f"written={result.get('changed_count')}",
                "summary": {"changed_count": result.get("changed_count"),
                            "skip_count": result.get("skip_count"),
                            "gesture": result.get("gesture")}}
    if op == "undo":
        result = eng.undo()
        return {"ok": True,
                "detail": f"undo undone={result.get('undone')} cell={result.get('cell')}",
                "summary": {"undone": result.get("undone"),
                            "cell": result.get("cell"),
                            "kind": result.get("kind")}}
    if op == "redo":
        result = eng.redo()
        return {"ok": True,
                "detail": f"redo redone={result.get('redone')} cell={result.get('cell')}",
                "summary": {"redone": result.get("redone"),
                            "cell": result.get("cell")}}
    return {"ok": False, "detail": f"unknown op: {op}"}


def replay_script(script: Any, *, seed: int = 1) -> dict[str, Any]:
    """驱动任意事件脚本；每个输入元素产生一条 transition 记录，永不抛出。"""
    if isinstance(script, (list, tuple)):
        events = list(script)
    elif script is None:
        events = []
    else:
        events = [script]
    eng = CellGrid()
    records: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        op_name = _to_str(event.get("op")) if isinstance(event, Mapping) \
            else type(event).__name__
        try:
            body = _dispatch_event(eng, event if isinstance(event, Mapping)
                                   else {"op": "__junk__", "value": event}, index)
        except Exception as exc:  # noqa: BLE001
            body = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        record = {"index": index, "op": op_name or "unknown",
                  "ok": bool(body.get("ok", False)),
                  "detail": _to_str(body.get("detail"), "")[:240]}
        if "summary" in body:
            record["summary"] = _deep_copy(body["summary"])
        records.append(record)
    dims = eng.dimensions
    final = {
        "grid_id": eng.grid.get("grid_id"),
        "row_ids": [_to_str(row.get("id")) for row in eng.grid["rows"]],
        "values": eng.values_view(),
        "active_cell": _deep_copy(eng.active_cell),
        "editing": eng.editing_view(),
        "invalid_cells": sorted(eng.invalid_cells),
        "undo_size": len(eng.undo_stack),
        "redo_size": len(eng.redo_stack),
        "dimensions": dims,
    }
    counts = {
        "rows": dims["rows"], "columns": dims["columns"],
        "invalid_cells": len(eng.invalid_cells),
        "editing_open": eng.editing is not None,
    }
    payload = {
        "seed": seed,
        "records": [{"op": r["op"], "ok": r["ok"]} for r in records],
        "final": final, "counts": counts, "counters": dict(eng.counters),
    }
    scenario_status = requirements_status()
    return {
        "ok": True,
        "events": len(events),
        "transitions": len(records),
        "transition_records": records,
        "final": final,
        "counts": counts,
        "grid": eng.grid,
        "engine_counters": dict(eng.counters),
        "rendered": render_grid(eng),
        "hash": canonical_hash(payload),
        "all_requirements_met": scenario_status["met"] == len(REQUIREMENTS),
        "requirements_met": scenario_status["met"],
    }


def run_all_scenarios() -> list[dict[str, Any]]:
    return [SCENARIO_FUNCTIONS[name]({}) for name in CORE_ENTRIES]


def requirements_status() -> dict[str, Any]:
    results = run_all_scenarios()
    items = []
    met = 0
    for req, result in zip(REQUIREMENTS, results):
        verified = result.get("fix_verified") is True
        met += int(verified)
        items.append({"id": req["id"], "entry": req["entry"],
                      "title": req["title"], "verified": verified})
    return {"met": met, "total": len(REQUIREMENTS), "items": items}


# ---------------------------------------------------------------------------
# 九个生命周期入口
# ---------------------------------------------------------------------------

def _load_bundle(cfg: Mapping[str, Any]) -> dict[str, Any]:
    replay = replay_script(CANONICAL_SCRIPT)
    files = []
    for item in BUNDLE_FILES:
        payload = {"name": item["name"], "kind": item["kind"],
                   "canonical_events": len(CANONICAL_SCRIPT)}
        files.append({"name": item["name"], "kind": item["kind"],
                      "bytes": len(canonical_json(payload))})
    return {
        "ok": True,
        "bundle_id": "celledit-demo-bundle",
        "schema": SCHEMA,
        "event_count": len(CANONICAL_SCRIPT),
        "file_count": len(files),
        "files": files,
        "config": _deep_copy(PIPELINE_CONFIG),
        "events": _deep_copy(CANONICAL_SCRIPT),
        "replay_hash": replay["hash"],
    }


def _build_bundle(cfg: Mapping[str, Any]) -> dict[str, Any]:
    replay = replay_script(CANONICAL_SCRIPT)
    status = requirements_status()
    counters = replay["engine_counters"]
    return {
        "ok": True,
        "pipeline_ok": (replay["events"] == len(CANONICAL_SCRIPT)
                        and replay["transitions"] == len(CANONICAL_SCRIPT)
                        and status["met"] == len(REQUIREMENTS)),
        "all_requirements_met": status["met"] == len(REQUIREMENTS),
        "requirements": status["items"],
        "summary": {
            "requirements_met": status["met"],
            "requirements_total": len(REQUIREMENTS),
            "canonical_events": len(CANONICAL_SCRIPT),
            "canonical_transitions": replay["transitions"],
            "cell_writes": counters["cell_writes"],
            "blocked_invalid": counters["blocked_invalid"],
            "paste_cells_written": counters["paste_cells_written"],
            "undo_performed": counters["undo_performed"],
            "redo_performed": counters["redo_performed"],
        },
        "replay_hash": replay["hash"],
    }


def _render_bundle(cfg: Mapping[str, Any]) -> dict[str, Any]:
    replay = replay_script(CANONICAL_SCRIPT)
    html_text = replay["rendered"]
    return {
        "ok": True,
        "html": html_text,
        "row_count": replay["counts"]["rows"],
        "column_count": replay["counts"]["columns"],
        "active_cell": replay["final"]["active_cell"],
        "invalid_cell_count": replay["counts"]["invalid_cells"],
        "editing_open": replay["counts"]["editing_open"],
        "contains_invalid_style": INVALID_BORDER in html_text,
        "contains_active_marker": "ced-cell-active" in html_text,
        "final_values": replay["final"]["values"],
    }


def _validate_bundle(cfg: Mapping[str, Any]) -> dict[str, Any]:
    replay = replay_script(CANONICAL_SCRIPT)
    canonical = validate_grid(replay["grid"])
    bad_grid_1 = {"schema": SCHEMA, "columns": CANONICAL_COLUMNS,
                  "rows": "nope"}
    bad_grid_2 = new_grid()
    bad_grid_2["rows"][0]["id"] = ""
    bad_grid_3 = new_grid()
    bad_grid_3["rows"][1]["id"] = bad_grid_3["rows"][0]["id"]
    bad_grid_4 = new_grid()
    bad_grid_4["rows"][0]["values"]["ghost"] = "x"
    bad_grid_5 = new_grid()
    bad_grid_5["rows"][0]["values"]["due"] = BAD_DATE_TEXT
    probes = [
        ("grid-rows-not-list", lambda: validate_grid(bad_grid_1)["valid"]),
        ("row-missing-id", lambda: validate_grid(bad_grid_2)["valid"]),
        ("duplicate-row-id", lambda: validate_grid(bad_grid_3)["valid"]),
        ("cell-unknown-column", lambda: validate_grid(bad_grid_4)["valid"]),
        ("cell-illegal-date", lambda: validate_grid(bad_grid_5)["valid"]),
    ]
    probe_results = [{"name": name, "rejected": (is_valid is False)}
                     for name, checker in probes
                     for is_valid in [checker()]]
    rejected_count = sum(1 for p in probe_results if p["rejected"])
    return {
        "ok": True,
        "valid_grid": canonical["valid"],
        "grid_validation": canonical,
        "bad_grids_rejected": rejected_count == len(probes),
        "bad_probe_count": len(probes),
        "probes": probe_results,
    }


def _metrics_bundle(cfg: Mapping[str, Any]) -> dict[str, Any]:
    replay = replay_script(CANONICAL_SCRIPT)
    return {
        "ok": True,
        "canonical_events": len(CANONICAL_SCRIPT),
        "counters": _deep_copy(replay["engine_counters"]),
        "final": _deep_copy(replay["final"]),
        "hash": replay["hash"],
    }


def _audit_bundle(cfg: Mapping[str, Any]) -> dict[str, Any]:
    stage_checks: list[tuple[str, Callable[[], dict[str, Any]],
                             Callable[[dict[str, Any]], bool]]] = [
        ("load", load_celledit, lambda r: r.get("event_count") == len(CANONICAL_SCRIPT)),
        ("build", build_celledit, lambda r: r.get("pipeline_ok") is True),
        ("blur-save", ced_blur_save, lambda r: r.get("fix_verified") is True),
        ("validate-block", ced_validate_block, lambda r: r.get("fix_verified") is True),
        ("switch-commit", ced_switch_commit, lambda r: r.get("fix_verified") is True),
        ("paste-split", ced_paste_split, lambda r: r.get("fix_verified") is True),
        ("undo-step", ced_undo_step, lambda r: r.get("fix_verified") is True),
        ("active-cell", ced_active_cell, lambda r: r.get("fix_verified") is True),
        ("canonical_replay", replay_celledit,
         lambda r: r.get("all_requirements_met") is True),
    ]
    events = []
    for stage, fn, predicate in stage_checks:
        try:
            result = fn(1)
            ok = bool(predicate(result))
            detail = f"ok={result.get('ok')} fix={result.get('fix_verified')} " \
                     f"pipeline={result.get('pipeline_ok')} met={result.get('all_requirements_met')}"
        except Exception as exc:  # noqa: BLE001
            ok = False
            detail = f"{type(exc).__name__}: {exc}"
        events.append({"stage": stage, "ok": ok, "detail": detail[:200]})
    return {
        "ok": all(e["ok"] for e in events),
        "passed": all(e["ok"] for e in events),
        "stage_count": len(events),
        "stages": [e["stage"] for e in events],
        "events": events,
    }


def _fallback_bundle(cfg: Mapping[str, Any]) -> dict[str, Any]:
    junk_args: list[Any] = [
        None, 1, "garbage", {"error": "网络断了"},
        {"x": [None, 1, object()], "value": object()},
        [{"op": "weird"}, None, 123],
        [{"type": "weird"}, "junk", None, 123],
        (),
    ]
    probes: list[dict[str, Any]] = []
    # 14 个其它入口各喂一种垃圾参数；不在这里回调 fallback 自身，避免递归重入。
    other_entries = [name for name in ALL_ENTRIES if name != "fallback_celledit"]
    for i, name in enumerate(other_entries):
        fn = globals().get(name)
        arg = junk_args[i % len(junk_args)]

        def _probe_entry(fn: Any = fn, arg: Any = arg) -> bool:
            if not callable(fn):
                return False
            result = fn() if isinstance(arg, tuple) else fn(arg)
            return isinstance(result, dict)
        try:
            safe = bool(_probe_entry())
        except Exception:  # noqa: BLE001
            safe = False
        probes.append({"name": f"entry:{name}:{type(arg).__name__}", "safe": safe})

    def _probe_engine_garbage() -> bool:
        eng = CellGrid()
        eng.update_edit(None)
        eng.update_edit(object())
        eng.begin_edit(object(), None)
        eng.paste(object())
        eng.switch_active(999, 999)
        return isinstance(eng.undo(), dict) and isinstance(eng.redo(), dict) \
            and isinstance(eng.commit_edit("enter"), dict)

    extra_probes = [
        ("engine:empty-undo-redo",
         lambda: isinstance(CellGrid().undo(), dict)
         and isinstance(CellGrid().redo(), dict)),
        ("replay:junk-script",
         lambda: isinstance(replay_script([{"type": "weird"}, "junk", None, 123]), dict)),
        ("engine:garbage-operations", _probe_engine_garbage),
    ]
    for name, checker in extra_probes:
        try:
            safe = bool(checker())
        except Exception:  # noqa: BLE001
            safe = False
        probes.append({"name": name, "safe": safe})

    probes_ok = sum(1 for p in probes if p["safe"])
    error = cfg.get("error")
    if error is not None:
        fallback_state = {
            "state": "error", "message": _to_str(error),
            "user_can_retry": True, "retry_button": "重试",
            "safe_mode": True, "last_good_state": "canonical-grid",
        }
    else:
        fallback_state = {
            "state": "ready", "message": "", "user_can_retry": False,
            "retry_button": None, "safe_mode": True,
        }
    return {
        "ok": probes_ok == FALLBACK_PROBE_COUNT,
        "all_safe": probes_ok == FALLBACK_PROBE_COUNT,
        "probes_ok": probes_ok,
        "probes_total": FALLBACK_PROBE_COUNT,
        "probes": probes,
        "fallback_state": fallback_state,
    }


def _determinism_bundle(cfg: Mapping[str, Any]) -> dict[str, Any]:
    first = replay_script(CANONICAL_SCRIPT)
    second = replay_script(CANONICAL_SCRIPT)
    h1, h2 = first["hash"], second["hash"]
    return {
        "ok": True,
        "deterministic": h1 == h2 and len(h1) == 64
                        and first["engine_counters"] == second["engine_counters"]
                        and first["final"] == second["final"],
        "hash": h1,
        "hashes": [h1, h2],
        "runs": 2,
    }


def _replay_bundle(cfg: Mapping[str, Any]) -> dict[str, Any]:
    script = cfg.get("script")
    return replay_script(CANONICAL_SCRIPT if script is None else script)


def load_celledit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("load_celledit", _load_bundle, args, kwargs)


def build_celledit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("build_celledit", _build_bundle, args, kwargs)


def render_celledit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("render_celledit", _render_bundle, args, kwargs)


def validate_celledit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("validate_celledit", _validate_bundle, args, kwargs)


def metrics_celledit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("metrics_celledit", _metrics_bundle, args, kwargs)


def audit_celledit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("audit_celledit", _audit_bundle, args, kwargs)


def fallback_celledit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("fallback_celledit", _fallback_bundle, args, kwargs)


def determinism_celledit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("determinism_celledit", _determinism_bundle, args, kwargs)


def replay_celledit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _call_entry("replay_celledit", _replay_bundle, args, kwargs)


# ---------------------------------------------------------------------------
# 直接运行：python3 -I web/celledit.py  -> 内置自检
# ---------------------------------------------------------------------------

def run_module_selftest() -> int:
    failures: list[str] = []

    def expect(name: str, cond: bool, detail: Any = "") -> None:
        print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")
        if not cond:
            failures.append(name)

    for name in ALL_ENTRIES:
        result = globals()[name](1)
        expect(f"entry {name}(1) ok-dict",
               isinstance(result, dict) and result.get("ok") is True,
               str(result.get("error", ""))[:120])
    for name in CORE_ENTRIES:
        result = globals()[name](1)
        expect(f"scenario {name} fix_verified", result.get("fix_verified") is True)
    fb = fallback_celledit(1)
    expect("fallback 17/17 safe", fb["all_safe"] and fb["probes_ok"] == 17,
           f"{fb['probes_ok']}/{fb['probes_total']}")
    d1 = determinism_celledit(1)
    d2 = determinism_celledit(1)
    expect("determinism hash stable 64-hex",
           d1["deterministic"] and len(d1["hash"]) == 64 and d1["hash"] == d2["hash"])
    rp = replay_celledit(1)
    expect("canonical replay all transitions ok",
           rp["events"] == len(CANONICAL_SCRIPT)
           and rp["transitions"] == len(CANONICAL_SCRIPT)
           and all(t["ok"] for t in rp["transition_records"]),
           f"events={rp['events']}")
    junk = replay_celledit([{"type": "weird"}, "junk", None, 123])
    expect("junk replay records failures without crash",
           junk["events"] == 4 and junk["transitions"] == 4
           and any(not t["ok"] for t in junk["transition_records"]))
    custom = replay_celledit([{"op": "init"}, {"op": "type_on_active", "text": "hello"}])
    expect("custom replay contains hello",
           custom["events"] == 2 and "hello" in custom["rendered"])
    audit = audit_celledit(1)
    expect("audit 9 stages passed", audit["passed"] and audit["stage_count"] == 9,
           str(audit["stages"]))
    print()
    if failures:
        print(f"MODULE SELFTEST FAILURES: {len(failures)} -> {failures}")
        return 1
    print("MODULE SELFTEST ALL PASS")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(run_module_selftest())
