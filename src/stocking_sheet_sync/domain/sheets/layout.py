from __future__ import annotations

import logging
import re
from collections import Counter
from copy import deepcopy
from datetime import date, timedelta

from stocking_sheet_sync.domain.products import (
    column_name,
    column_number,
    inspect_sheet,
    normalize_text,
)
from stocking_sheet_sync.domain.sheets.totals import column_total_rows

LOG = logging.getLogger(__name__)
HISTORY_METRICS = {"history", "history_net"}


def dated_forecast_rules(rules: dict, report: dict) -> dict:
    """
    功能说明：根据实际计算窗口生成各平台后续周期日期表头。

    参数：
        rules：结构配置，包含平台日期表头前缀。
        report：按款式保存实际历史起止日期的预测报告。
    返回值：含日期标题映射的配置副本；日期包含首尾，保持实际查询窗口。
    """
    periods = set()
    for group in report["groups"]:
        window = group.get("window")
        if not window:
            continue
        start = date.fromisoformat(window["history_start"])
        end = date.fromisoformat(window["history_end"]) - timedelta(days=1)
        periods.add(
            f"{start.year % 100:02d}.{start.month}.{start.day}-"
            f"{end.year % 100:02d}.{end.month}.{end.day}"
        )
    result = deepcopy(rules)
    if periods:
        label = "、".join(sorted(periods))
        result["forecast"]["future_headers"] = {
            pid: settings["future_prefix"] + label for pid, settings in rules["platforms"].items()
        }
        LOG.debug("后续周期日期表头生成：periods=%s", sorted(periods))
    return result


def _recognize_column(cells: dict, col: int, row: int, config: dict, rules: dict) -> list[dict]:
    """识别 cells 中 col 列 row 行表头；config/rules 提供规则，相邻同期列区分人工历史列。"""
    label = cells.get(f"{column_name(col)}{row}", {}).get("value", "")
    previous = cells.get(f"{column_name(col - 1)}{row}", {}).get("value", "") if col > 1 else ""
    left = _recognize(previous, config, rules)
    day = r"\d{2}\.(?:[1-9]|1[0-2])\.(?:[1-9]|[12]\d|3[01])"
    period = day + "-" + day
    for pid, settings in rules["platforms"].items():
        prefix = settings.get("future_prefix")
        if (
            prefix
            and re.fullmatch(
                re.escape(normalize_text(prefix)) + period + r"(?:、" + period + r")*",
                normalize_text(label),
            )
            and any(m["platform"] == pid and m["metric"] == "previous" for m in left)
        ):
            return [{"platform": pid, "metric": "future", "period": None}]
    return _recognize(label, config, rules)


def _recognize(label: str, config: dict, rules: dict) -> list[dict]:
    """识别 label 的平台与指标；config 提供别名，rules 提供标题与区间正则。"""
    normalized = normalize_text(label)
    matches = []
    for platform in config["platforms"]:
        pid = platform["id"]
        titles = rules["platforms"][pid]
        for metric in ("sales", "demand"):
            labels = [titles[metric], *platform[f"{metric}_headers"]]
            if normalized in {normalize_text(v) for v in labels}:
                matches.append({"platform": pid, "metric": metric, "period": None})
        for metric in sorted(HISTORY_METRICS):
            pattern = titles.get(f"{metric}_pattern")
            match = re.fullmatch(pattern, normalized) if pattern else None
            if match:
                matches.append({"platform": pid, "metric": metric, "period": match["period"]})
    forecast = rules.get("forecast", {})
    if normalized and (
        normalized == normalize_text(forecast.get("company_header", ""))
        or normalized.startswith(
            normalize_text(forecast.get("company_prefix", "全公司近30天出库 "))
        )
    ):
        matches.append({"platform": "company", "metric": "sales", "period": None})
    for platform in config["platforms"]:
        for metric in ("previous", "future", "forecast"):
            suffix = forecast.get(f"{metric}_suffix")
            labels = (
                [
                    template.format(platform=platform["name"])
                    for template in [
                        forecast["forecast_header"],
                        *forecast.get("forecast_aliases", []),
                    ]
                ]
                if metric == "forecast" and "forecast_header" in forecast
                else [platform["name"] + suffix]
                if suffix
                else []
            )
            if normalized in {normalize_text(value) for value in labels}:
                matches.append({"platform": platform["id"], "metric": metric, "period": None})
    return matches


def _bounds(area: str) -> tuple[int, int, int, int]:
    """把合并范围 area 转为左列、上行、右列、下行。"""
    match = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", area)
    if not match:
        raise ValueError("合并范围格式无效")
    left, top, right, bottom = match.groups()
    return column_number(left), int(top), column_number(right), int(bottom)


def plan_market_layout(
    snapshot: dict, config: dict, rules: dict, *, recent_only: bool = False, forecast: bool = False
) -> dict:
    """
    功能说明：生成市场部字段调整预览，保留数量并对无法确定的结构给出阻断原因。

    参数：
        snapshot：完整工作表快照，包含精确坐标、值、公式及合并范围。
        config：商品字段与平台别名配置。
        rules：经过校验的结构规则，包含新品年份和往年区间表头配置。
        recent_only：仅补近30天列，老品已有历史字段原样保留，缺少的历史字段不生成。
        forecast：为老款补齐公式预估所需字段及全公司列，已有历史列保留。

    返回值：款式分类、现有字段、目标字段、拟议操作与问题；不执行表格写入。
    """
    LOG.debug("开始市场部结构预览：sheet_id=%s", snapshot["sheet_id"])
    product = inspect_sheet(snapshot, config)
    cells = snapshot["cells"]
    header_row = config["matching"]["header_rows"]
    group_row = rules["layout"]["group_row"]
    issues, warnings, operations, existing, fields = [], [], [], [], []
    style_rows = []
    pattern = re.compile(rules["layout"]["style_pattern"])
    for row in product["rows"]:
        match = pattern.match(str(row["style"] or "").strip())
        year = int(match["year"]) if match and match["year"].isdigit() else None
        target_year = rules["layout"]["new_year"]
        category = (
            "new"
            if year == target_year
            else "legacy"
            if year is not None and year < target_year
            else "unknown"
        )
        style_rows.append(
            {"row": row["row"], "style": row["style"], "sku": row["sku"], "category": category}
        )
        if row["issues"]:
            issues.append(
                {"reason": "product_row_invalid", "row": row["row"], "details": row["issues"]}
            )
    categories = {r["category"] for r in style_rows}
    category = next(iter(categories)) if len(categories) == 1 else "mixed"
    supported = category in {"new", "legacy"} or (recent_only and categories == {"new", "legacy"})
    template = "legacy" if category == "mixed" else category
    if not style_rows:
        issues.append({"reason": "no_product_rows"})
    elif not supported:
        issues.append(
            {"reason": "style_classification_unresolved", "categories": sorted(categories)}
        )

    market_names = {normalize_text(v) for v in config["matching"]["market_headers"]}
    markers = [
        c
        for c in range(1, snapshot["column_count"] + 1)
        if normalize_text(cells[f"{column_name(c)}{group_row}"].get("value")) in market_names
    ]
    start = end = None
    original_merge = None
    if len(markers) != 1:
        issues.append(
            {"reason": "market_group_unresolved", "columns": [column_name(c) for c in markers]}
        )
    else:
        start = end = markers[0]
        for area in snapshot["merges"]:
            left, top, right, bottom = _bounds(area)
            if left <= start <= right and top <= group_row <= bottom:
                if top != group_row or bottom != group_row:
                    issues.append({"reason": "market_group_crosses_header_rows", "range": area})
                original_merge = area
                start, end = left, right
                break

        # 只接纳紧邻分组且分类行完全空白的已知字段，不能跨过其他部门标题或合并范围。
        def recoverable(col):
            if not 1 <= col <= snapshot["column_count"]:
                return False
            cell = cells[f"{column_name(col)}{group_row}"]
            if cell.get("value") not in (None, "") or cell.get("formula"):
                return False
            for area in snapshot["merges"]:
                left, top, right, bottom = _bounds(area)
                if left <= col <= right and top <= group_row <= bottom:
                    return False
            return len(_recognize_column(cells, col, header_row, config, rules)) == 1

        while recoverable(start - 1):
            start -= 1
        while recoverable(end + 1):
            end += 1
        for c in range(start, end + 1):
            col = column_name(c)
            header = cells[f"{col}{header_row}"]
            label = header.get("value", "")
            matches = _recognize_column(cells, c, header_row, config, rules)
            filled = sum(
                cells[f"{col}{r['row']}"].get("value") not in (None, "")
                or bool(cells[f"{col}{r['row']}"].get("formula"))
                for r in style_rows
            )
            item = {"column": col, "header": label, "filled_product_cells": filled}
            if len(matches) == 1 and not header.get("formula"):
                item.update(matches[0])
            else:
                combined = normalize_text(label) in {
                    normalize_text(v) for v in config["matching"]["combined_headers"]
                }
                issues.append(
                    {
                        "reason": "combined_platform_column"
                        if combined
                        else "unrecognized_or_ambiguous_header",
                        **item,
                    }
                )
            existing.append(item)

    mapped = {}
    for item in existing:
        if "platform" not in item:
            continue
        key = (item["platform"], item["metric"])
        if key in mapped:
            issues.append(
                {
                    "reason": "duplicate_field",
                    "platform": key[0],
                    "metric": key[1],
                    "columns": [mapped[key]["column"], item["column"]],
                }
            )
        else:
            mapped[key] = item

    if supported:
        if forecast and template != "legacy":
            issues.append({"reason": "forecast_requires_legacy_styles"})
        company = mapped.get(("company", "sales"))
        if company or rules.get("company_source", {}).get("automatic"):
            fields.append(
                {
                    "platform": "company",
                    "platform_name": "全公司",
                    "metric": "sales",
                    "header": rules["company_source"]["header"]
                    if rules.get("company_source", {}).get("automatic")
                    else company["header"],
                    "period_label": None,
                    "source_column": company["column"] if company else None,
                    "target_column": column_name(start) if start else None,
                    "filled_product_cells": company["filled_product_cells"] if company else 0,
                }
            )
        for pid in rules["layout"]["platform_order"]:
            titles = rules["platforms"][pid]
            metrics = titles.get(f"{template}_metrics", rules["layout"][f"{template}_metrics"])
            periods = {
                v["period"] for (p, m), v in mapped.items() if p == pid and m in HISTORY_METRICS
            }
            if recent_only and template == "legacy":
                metrics = [m for m in metrics if m not in HISTORY_METRICS or (pid, m) in mapped]
            extended = {"previous", "future", "forecast"}
            if forecast:
                metrics = [m for m in metrics if m in HISTORY_METRICS]
                metrics += rules["forecast"]["metrics"]
            elif any((pid, metric) in mapped for metric in extended):
                metrics = [m for m in metrics if m != "demand"]
                metrics += [
                    m for m in rules["forecast"]["metrics"] if m in extended and (pid, m) in mapped
                ]
                metrics.append("demand")
            configured_period = None if recent_only else rules.get("history_periods", {}).get(pid)
            if configured_period:
                periods.add(normalize_text(configured_period))
            if category == "legacy" and not recent_only and len(periods) > 1:
                issues.append(
                    {
                        "reason": "history_period_conflict",
                        "platform": pid,
                        "periods": sorted(periods),
                    }
                )
            period = next(iter(periods)) if len(periods) == 1 else None
            selected = config.get("selected_platforms")
            inactive = bool(selected and pid not in selected)
            if inactive:
                metrics = [m for p, m in mapped if p == pid]
            for metric in metrics:
                source = mapped.get((pid, metric))
                title = (
                    source["header"]
                    if source and metric == "demand"
                    else rules["forecast"]["forecast_header"].format(
                        platform=next(p["name"] for p in config["platforms"] if p["id"] == pid)
                    )
                    if metric == "forecast"
                    else next(p["name"] for p in config["platforms"] if p["id"] == pid)
                    + rules["forecast"][f"{metric}_suffix"]
                    if metric in extended
                    else titles[metric]
                )
                if metric == "future":
                    if source and source["filled_product_cells"]:
                        title = source["header"]
                    else:
                        title = rules["forecast"].get("future_headers", {}).get(pid) or (
                            source["header"] if source else title
                        )
                if metric in HISTORY_METRICS:
                    title = (
                        source["header"]
                        if source
                        else titles[metric].format(period=period)
                        if period
                        else None
                    )
                    if title is None:
                        issues.append(
                            {"reason": "history_period_required", "platform": pid, "metric": metric}
                        )
                if inactive and source:
                    title = source["header"]
                fields.append(
                    {
                        "platform": pid,
                        "platform_name": next(
                            p["name"] for p in config["platforms"] if p["id"] == pid
                        ),
                        "metric": metric,
                        "header": title,
                        "period_label": source.get("period")
                        if source
                        else period
                        if metric in HISTORY_METRICS
                        else None,
                        "source_column": source["column"] if source else None,
                        "target_column": column_name(start + len(fields)) if start else None,
                        "filled_product_cells": source["filled_product_cells"] if source else 0,
                    }
                )
        wanted = {(f["platform"], f["metric"]) for f in fields}
        for key, item in mapped.items():
            if key not in wanted:
                issues.append({"reason": "extra_metric_preserved", **item})

    if not issues:
        sequence = [item["column"] for item in existing]
        for index, field in enumerate(fields):
            source = field["source_column"]
            target = field["target_column"]
            if source is None:
                sequence.insert(index, f"new:{index}")
                operations.append(
                    {
                        "action": "insert_market_column",
                        "position": target,
                        "platform": field["platform"],
                        "metric": field["metric"],
                    }
                )
            else:
                current_index = sequence.index(source)
                if current_index != index:
                    operations.append(
                        {
                            "action": "move_market_column",
                            "source": column_name(start + current_index),
                            "position": target,
                            "original_source_column": source,
                        }
                    )
                    sequence.insert(index, sequence.pop(current_index))
            current = cells[f"{source}{header_row}"].get("value", "") if source else ""
            if current != field["header"]:
                operations.append(
                    {
                        "action": "set_market_field_header",
                        "cell": f"{target}{header_row}",
                        "before": current,
                        "after": field["header"],
                    }
                )
        desired_merge = (
            f"{column_name(start)}{group_row}:{column_name(start + len(fields) - 1)}{group_row}"
        )
        if (
            original_merge != desired_merge
            or cells[f"{column_name(markers[0])}{group_row}"].get("value")
            != rules["layout"]["market_header"]
        ):
            operations.append(
                {
                    "action": "set_market_group_header",
                    "before_range": original_merge or f"{column_name(markers[0])}{group_row}",
                    "after_range": desired_merge,
                    "header": rules["layout"]["market_header"],
                }
            )
        if any(op["action"] == "insert_market_column" for op in operations):
            warnings.append("插入市场部列会使右侧列位置顺移；预览不修改其他部门内容或汇总公式。")

    for field in fields:
        LOG.debug(
            "市场部字段预览：platform=%s metric=%s source=%s target=%s filled=%d",
            field["platform"],
            field["metric"],
            field["source_column"],
            field["target_column"],
            field["filled_product_cells"],
        )
    status = "needs_review" if issues else "changes_proposed" if operations else "ready"
    LOG.log(
        logging.WARNING if issues else logging.DEBUG,
        "市场部结构预览完成：status=%s rows=%d fields=%d operations=%d issues=%d",
        status,
        len(style_rows),
        len(fields),
        len(operations),
        len(issues),
    )
    return {
        "spreadsheet_token": snapshot.get("spreadsheet_token"),
        "title": snapshot.get("title"),
        "sheet_id": snapshot["sheet_id"],
        "revision": snapshot.get("revision"),
        "status": status,
        "category": category,
        "style_rows": style_rows,
        "style_counts": dict(Counter(r["style"] for r in style_rows)),
        "market_range": f"{column_name(start)}:{column_name(end)}" if start else None,
        "existing_fields": existing,
        "target_fields": fields,
        "operations": operations,
        "issues": issues,
        "warnings": warnings,
        "preview_only": True,
    }


def build_update(snapshot: dict, config: dict, rules: dict, *, forecast: bool = False) -> dict:
    """
    功能说明：为新品及老品生成补齐近30天销量列和市场部合并表头的顺序执行请求。

    参数：
        snapshot：包含完整值、公式、样式和布局的工作表快照。
        config：商品和平台别名配置。
        rules：市场部结构规则。
        forecast：是否补齐老款公式预估的历史、预估与全公司字段。

    返回值：结构预览、服务端操作、原列到新列映射及新增列位置。
    """
    report = plan_market_layout(snapshot, config, rules, recent_only=True, forecast=forecast)
    if report["issues"]:
        raise ValueError("实际执行仅支持结构明确的表格，请先查看结构预览")
    if any(o["action"] == "move_market_column" for o in report["operations"]):
        raise ValueError("平台顺序需要调整，请先核对；补列命令不移动现有平台列")
    if any(f["metric"] == "demand" and not f["source_column"] for f in report["target_fields"]):
        raise ValueError("必须已存在各平台需求列，才能补齐对应销量列")
    if "layout" not in snapshot:
        raise ValueError("执行前必须读取完整布局和样式")
    operations = []
    total_formulas = {}
    inherited_columns = {}
    product_rows = [r["row"] for r in inspect_sheet(snapshot, config)["rows"]]
    sid = snapshot["sheet_id"]

    def add(method, endpoint, **body):
        operations.append({"method": method, "endpoint": endpoint, "body": body})

    def set_value(cell, value):
        add(
            "POST",
            "values_batch_update",
            valueRanges=[{"range": f"{sid}!{cell}:{cell}", "values": [[value]]}],
        )

    inserts = [o for o in report["operations"] if o["action"] == "insert_market_column"]
    mapping = {column_name(c): c for c in range(1, snapshot["column_count"] + 1)}
    group_changes = [o for o in report["operations"] if o["action"] == "set_market_group_header"]
    if group_changes:
        change = group_changes[0]
        if change["before_range"] in snapshot["merges"]:
            add("POST", "unmerge_cells", range=f"{sid}!{change['before_range']}")
    for item in inserts:
        position = column_number(item["position"])
        add(
            "POST",
            "insert_dimension_range",
            dimension={
                "sheetId": sid,
                "majorDimension": "COLUMNS",
                "startIndex": position - 1,
                "endIndex": position,
            },
            inheritStyle="AFTER",
        )
        mapping = {old: new + (new >= position) for old, new in mapping.items()}
    for field in report["target_fields"]:
        if field["source_column"]:
            continue
        demand = next(
            f
            for f in report["target_fields"]
            if (field["platform"] == "company" or f["platform"] == field["platform"])
            and f["metric"] == "demand"
        )
        target = field["target_column"]
        right_source = min(value for value in mapping.values() if value > column_number(target))
        inherited_columns[target] = column_name(right_source)
        for total in column_total_rows(snapshot, demand["source_column"], target, product_rows):
            total_formulas[total["target_cell"]] = total["formula"]
            set_value(total["target_cell"], {"type": "formula", "text": total["formula"]})
        label_width = sum(2 if ord(c) > 127 else 1 for c in field["header"]) * 8 + 16
        add(
            "PUT",
            "dimension_range",
            dimension={
                "sheetId": sid,
                "majorDimension": "COLUMNS",
                "startIndex": column_number(target),
                "endIndex": column_number(target),
            },
            dimensionProperties={"fixedSize": label_width},
        )
    for item in report["operations"]:
        if item["action"] == "set_market_field_header":
            set_value(item["cell"], item["after"])
    if group_changes:
        change = group_changes[0]
        left, top, right, _ = _bounds(change["after_range"])
        # 只清理经过结构规划确认的市场部组表头，保留其他部门内容。
        add(
            "POST",
            "values_batch_update",
            valueRanges=[
                {
                    "range": f"{sid}!{change['after_range']}",
                    "values": [[change["header"], *["" for _ in range(right - left)]]],
                }
            ],
        )
        add("POST", "merge_cells", range=f"{sid}!{change['after_range']}", mergeType="MERGE_ALL")
    LOG.debug(
        "近30天补列请求生成：sheet_id=%s inserted=%d operations=%d",
        sid,
        len(inserts),
        len(operations),
    )
    return {
        "forecast": forecast,
        "report": report,
        "operations": operations,
        "column_mapping": {k: column_name(v) for k, v in mapping.items()},
        "inserted_columns": [i["position"] for i in inserts],
        "total_formulas": total_formulas,
        "inherited_columns": inherited_columns,
    }
