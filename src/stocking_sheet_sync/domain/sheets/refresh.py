"""同单更新。只按确切的商品编码和人工需求表头对齐，绝不按行号搬需求。"""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, field

from stocking_sheet_sync.domain.products import (
    column_name,
    column_number,
    inspect_sheet,
    normalize_text,
    units,
)


def content(cell):
    """比较公式本身，不把随需求变化的计算结果当成人工编辑。"""
    return (cell.get("formula") or cell.get("value"), cell.get("note"), cell.get("rich_text"))


def occupied(cell):
    return any(v not in (None, "") for v in content(cell))


class Grid:
    def __init__(self, snapshot, config):
        self.snapshot = snapshot
        self.cells = snapshot["cells"]
        self.token = snapshot["spreadsheet_token"]
        self.sid = snapshot["sheet_id"]
        self.revision = snapshot["revision"]
        mapping = inspect_sheet(snapshot, config)
        rows = mapping["rows"]
        if not rows or any(r["issues"] or not r["style"] for r in rows):
            raise ValueError("商品编码重复、缺失或款式不完整，保留原工作表")
        self.rows = {r["sku"]: r["row"] for r in rows}
        self.products = {r["sku"]: (r["style"], r["name"], r["spec"]) for r in rows}
        m = config["matching"]
        self.height = m["header_rows"]
        self.columns = [column_name(i + 1) for i in range(snapshot["column_count"])]
        self.headers = {
            c: tuple(
                normalize_text(self.cells[f"{c}{r}"].get("value"))
                for r in range(1, self.height + 1)
            )
            for c in self.columns
        }
        self.structure = (
            self.sid,
            self.headers,
            sorted(snapshot["merges"]),
            self.rows,
            self.products,
        )
        aliases = {
            normalize_text(h): p["id"] for p in config["platforms"] for h in p["demand_headers"]
        }
        other = {normalize_text(h) for h in m.get("other_demand_headers", [])}
        groups = {
            normalize_text(g): {normalize_text(h) for h in children}
            for g, children in m.get("demand_header_groups", {}).items()
        }
        parents = {}
        for rng in snapshot["merges"]:
            left, top, right, bottom = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", rng).groups()
            if int(top) >= self.height:
                continue
            for i in range(column_number(left), column_number(right) + 1):
                parents.setdefault(column_name(i), set()).add(self.headers[left][int(top) - 1])
        self.demands = {}
        for col, labels in self.headers.items():
            name = labels[-1]
            groups_here = set(labels[:-1]) | parents.get(col, set())
            if name in aliases:
                key = aliases[name]
                if mapping["columns"][key]["demand"] != col:
                    raise ValueError(f"平台需求表头重复或分组异常 {name}")
            elif name in other:
                key = name
            else:
                group = next((g for g in groups_here if name in groups.get(g, ())), None)
                if not group:
                    continue
                key = group + "/" + name
            if key in self.demands:
                raise ValueError(f"人工需求列重复 {name}")
            self.demands[key] = col
        if not self.demands:
            raise ValueError("未识别人工需求栏，停止更新")

    def number(self):
        return self.snapshot["row_count"]


@dataclass
class Migration:
    values: dict = field(default_factory=dict)
    conflicts: int = 0
    removed: int = 0


def carry(old: Grid, fresh: Grid) -> Migration:
    result = Migration()
    for sku, r in old.rows.items():
        if sku in fresh.rows and old.products[sku][0] != fresh.products[sku][0]:
            raise ValueError(f"商品编码 {sku} 的款号变化，不能继承需求")
        for key, col in old.demands.items():
            src = old.cells[f"{col}{r}"]
            if not occupied(src):
                continue
            if sku not in fresh.rows or key not in fresh.demands:
                result.removed += 1
                continue
            dst = f"{fresh.demands[key]}{fresh.rows[sku]}"
            target = fresh.cells[dst]
            if occupied(target):
                result.conflicts += int(content(src) != content(target))
                continue
            if src.get("formula") or src.get("rich_text") or src.get("note"):
                raise ValueError(f"{col}{r} 含公式、富文本或备注，需人工核对")
            result.values[dst] = units(src.get("value"))
    return result


@dataclass
class Plan:
    expected: dict
    values: dict
    insert: tuple[int, int] | None = None


def blank_plan(grid, values):
    expected = deepcopy(grid.snapshot)
    for addr, value in values.items():
        if occupied(grid.cells[addr]):
            raise ValueError(f"{addr} 已有内容，不能覆盖")
        expected["cells"][addr] = {"value": value}
    return Plan(expected, values)


def shift(text, first, count):
    """仅用于核验插行后系统自动调整的本表引用。"""

    def move(match):
        n = int(match[2])
        return match[1] + str(n + count if n >= first else n)

    return re.sub(r"(\$?[A-Z]+\$?)(\d+)", move, text)


def change_plan(old: Grid, fresh: Grid) -> Plan | None:
    """相同列布局，允许连续插入一批商品行。删除、调序等转入隔离迁移。"""
    if old.headers != fresh.headers or old.sid != fresh.sid or old.demands != fresh.demands:
        return None
    added = [r for sku, r in fresh.rows.items() if sku not in old.rows]
    count = len(added)
    first = min(added, default=old.number() + 1)
    if added != list(range(first, first + count)):
        return None
    if any(
        fresh.rows.get(k) != r + count * (r >= first) or old.products[k] != fresh.products[k]
        for k, r in old.rows.items()
    ):
        return None
    if sorted(shift(m, first, count) for m in old.snapshot["merges"]) != sorted(
        fresh.snapshot["merges"]
    ):
        return None
    if count and any(
        int(re.search(r"\d+", m)[0]) < first <= int(re.search(r"\d+$", m)[0])
        for m in old.snapshot["merges"]
    ):
        return None
    expected = deepcopy(old.snapshot)
    expected["merges"] = fresh.snapshot["merges"]
    expected["row_count"] += count
    cells = expected["cells"] = {}
    writes = {}
    manual = set(old.demands.values())
    for addr, cell in old.cells.items():
        dest = shift(addr, first, count)
        cells[dest] = deepcopy(cell)
        if count and cell.get("formula"):
            cells[dest]["formula"] = shift(cell["formula"], first, count)
    if any(
        occupied(v)
        for a, v in fresh.cells.items()
        if int(re.search(r"\d+", a)[0]) > expected["row_count"]
    ):
        return None
    for r in range(1, expected["row_count"] + 1):
        for c in old.columns:
            a = f"{c}{r}"
            new = fresh.cells.get(a, {})
            before = cells.setdefault(a, {})
            if content(before) == content(new):
                continue
            if r in added:
                if new.get("note") or new.get("rich_text"):
                    return None
                if new.get("formula"):
                    formula = new["formula"]
                    if not re.fullmatch(
                        r"=SUM\([A-Z]+\d+(?:[:,][A-Z]+\d+)+\)|=[A-Z]+\d+-[A-Z]+\d+", formula
                    ):
                        return None
                    if any(int(n) != r for n in re.findall(r"\d+", formula)):
                        return None
                    writes[a] = {"type": "formula", "text": formula}
                elif type(new.get("value")) in (str, int, float) and not str(
                    new["value"]
                ).startswith("="):
                    writes[a] = new["value"]
                else:
                    return None
            elif c in manual and r in fresh.rows.values():
                if occupied(before):
                    continue
                if new.get("formula") or new.get("note") or new.get("rich_text"):
                    return None
                writes[a] = units(new["value"])
            elif (
                r > max(fresh.rows.values())
                and count
                and new.get("formula")
                and before.get("formula")
            ):
                # 插到合计行之前时，飞书可能未扩展 SUM 的终点。只允许修正完整商品合计。
                start = min(old.rows.values())
                end = max(old.rows.values())
                if (
                    before["formula"] != f"=SUM({c}{start}:{c}{end})"
                    or new["formula"] != f"=SUM({c}{start}:{c}{end + count})"
                ):
                    return None
                writes[a] = {"type": "formula", "text": new["formula"]}
            else:
                return None
            cells[a] = deepcopy(new)
    return Plan(expected, writes, (first, count) if count else None)
