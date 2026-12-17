from __future__ import annotations

import csv
import json
import logging
import re
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path

from stocking_sheet_sync.domain.forecast import allocate_forecast
from stocking_sheet_sync.domain.periods import forecast_window
from stocking_sheet_sync.domain.products import match_catalog, normalize_text, units
from stocking_sheet_sync.domain.sheets.company import read_company_sales
from stocking_sheet_sync.domain.sheets.layout import plan_market_layout
from stocking_sheet_sync.infrastructure.warehouse import ForecastReader
from stocking_sheet_sync.services.reasons import WINDOW_NAMES, platform_reason

LOG = logging.getLogger(__name__)


def log_platform_result(style: str, platform_name: str, item: dict) -> None:
    """
    功能说明：用中文说明单平台数据检查结果，区分计算完成和实际写入。

    参数：
        style：当前款号。
        platform_name：配置中的平台显示名称。
        item：包含状态、输入、预测和问题的试算结果。
    返回值：无，记录简短业务日志及DEBUG诊断信息。
    """
    inputs = item.get("inputs", {})
    missing = [label for key, label in WINDOW_NAMES.items() if key not in inputs]
    if missing:
        text = f"历史数据暂不可填；预测未计算；原因：{platform_reason(item)}"
    else:
        recent = sum(inputs.get("current", {}).values())
        text = f"历史数据可用（近30天{recent}件）；"
        if item["status"] == "ready":
            text += f"预估{item['forecast']['total']}件，待写入"
        else:
            text += f"预测未计算：{platform_reason(item)}"
    LOG.log(
        logging.INFO if item["status"] == "ready" else logging.WARNING,
        "%s｜%s：%s",
        style,
        platform_name,
        text,
    )
    LOG.debug(
        "平台试算明细：style=%s platform=%s status=%s issues=%s",
        style,
        item["platform"],
        item["status"],
        item.get("issues", []),
    )


def quantities(source: dict, skus: list[str], *, absent_is_zero: bool) -> dict[str, int]:
    """将 source 的完整有效结果映射到 skus；absent_is_zero 控制明细无出库补零。"""
    if source["issues"]:
        raise ValueError("来源校验未通过：" + ",".join(source["issues"]))
    by_sku = defaultdict(list)
    for row in source["rows"]:
        by_sku[row["sku"]].append(row)
    result = {}
    for sku in skus:
        values = by_sku[sku]
        if not values and absent_is_zero:
            result[sku] = 0
        elif len(values) == 1 and values[0]["status"] == "matched":
            result[sku] = values[0]["quantity"]
        else:
            raise ValueError(f"SKU销量缺失或不唯一：{sku}")
    return result


def sheet_history_quantities(
    snapshot: dict,
    rows: list[dict],
    fields: dict,
    group: dict,
    platform: str,
    metric: str,
    layout_rules: dict,
    header_row: int,
) -> dict[str, int]:
    """
    功能说明：去年后续周期来源不可用时，按日期表头核对表内完整历史数量。

    参数：
        snapshot：写入前的飞书工作表快照。
        rows：已解析的商品行及其精确SKU。
        fields：市场部现有平台历史列的映射。
        group：当前款式、SKU及对应的预测日期窗口。
        platform：平台标识。
        metric：历史窗口标识，仅historical_future具备可核对的日期表头。
        layout_rules：后续周期表头规则。
        header_row：平台字段所在的表头行。
    返回值：按SKU映射的非负整数件数；窗口或任一单元格不可靠时抛错。
    """
    if metric != "historical_future":
        raise ValueError("表内近30天历史值缺少日期证据，不能替代不可用的数据来源")
    column = fields.get((platform, metric))
    if not column:
        raise ValueError("表内缺少对应历史列")
    window = group["window"]
    future_column = fields.get((platform, "historical_future"))
    if not future_column:
        raise ValueError("表内缺少去年后续周期列，无法核对历史窗口")
    start = date.fromisoformat(window["history_start"])
    end = date.fromisoformat(window["history_end"]) - timedelta(days=1)
    period = (
        f"{start.year % 100:02d}.{start.month}.{start.day}-"
        f"{end.year % 100:02d}.{end.month}.{end.day}"
    )
    prefix = layout_rules["platforms"][platform]["future_prefix"]
    header = snapshot["cells"][f"{future_column}{header_row}"].get("value")
    normalized_header = normalize_text(header)
    normalized_prefix = normalize_text(prefix)
    if not normalized_header.startswith(normalized_prefix) or normalize_text(
        period
    ) not in normalized_header[len(normalized_prefix) :].split("、"):
        raise ValueError(f"表内后续周期表头与预估日不符：{header}")
    matched = [row for row in rows if row["style"] == group["style"]]
    if len(matched) != len(group["skus"]) or {r["sku"] for r in matched} != set(group["skus"]):
        raise ValueError("表内商品行与数仓SKU不一致")
    result = {}
    for row in matched:
        address = f"{column}{row['row']}"
        cell = snapshot["cells"][address]
        if cell.get("formula") or cell.get("value") in (None, ""):
            raise ValueError(f"表内历史数量缺失或是公式：{address}")
        try:
            result[row["sku"]] = units(cell["value"])
        except ValueError as error:
            raise ValueError(f"表内历史数量无效：{address}，{error}") from error
    return result


def inspect_forecast(
    reader: ForecastReader,
    styles: list[str],
    as_of: date,
    sales_config: dict,
    sources: dict,
    rules: dict,
    layout_rules: dict,
    *,
    requested_rows: list[dict] | None = None,
    snapshot: dict | None = None,
    company_window=None,
    new_history: bool | None = None,
    legacy_history: bool = True,
    forecast_deadline: date | None = None,
    zero_shipment_dates: dict[str, list[str]] | None = None,
) -> dict:
    """
    功能说明：逐款逐平台组装真实历史数据，生成只读预测及待核对证据。

    参数：
        reader：本项目独立只读数仓客户端。
        styles：按款号诊断时的试算范围；传入表格商品行时以商品行款号为准。
        as_of：明确指定的预估日，当前窗口不含当天。
        sales_config：现有平台明细及快照配置。
        sources：预测主数据、日快照与全公司来源状态配置。
        rules：季节和分配计算规则。
        layout_rules：款号年份分类规则，新品与未知款不参与自动预测。
        requested_rows：可选需求表商品行，仅按其中SKU查询主数据、标签及销量。
        snapshot：可选原始表格快照，用于读取全公司近30天销量。
        company_window：可选公司出库查询函数，用于补齐表内缺失的公司销量。
        forecast_deadline：本单已确认的截止日期。
        zero_shipment_dates：本单按平台确认的零出库日，只用于去年后续周期。
    返回值：款式主数据、日期、来源查询证据、各平台结果及汇总；不写飞书或状态库。
    """
    styles = sorted(set(styles))
    pattern = re.compile(layout_rules["layout"]["style_pattern"])
    requested = None
    if requested_rows is None:
        catalog = reader.styles(sources["catalog"], styles)
    else:
        requested = deepcopy(requested_rows)
        if not requested:
            raise ValueError("需求表没有待查询商品")
        styles = sorted({str(row["style"]) for row in requested})
        wanted = sorted(
            {row["sku"] for row in requested if isinstance(row["sku"], str) and row["sku"]}
        )
        catalog = reader.catalog(sources["catalog"], wanted)
        catalog = [record for record in catalog if record["sku"] in wanted]
        match_catalog({"rows": requested}, catalog)
        LOG.debug("按需求表读取主数据：rows=%d skus=%d", len(requested), len(wanted))

    def is_new(style):
        match = pattern.match(str(style))
        return bool(match and match["year"] == f"{layout_rules['layout']['new_year']:02d}")

    legacy_rows = [
        row for row in requested or [] if new_history is None or not is_new(row["style"])
    ]
    company_source = read_company_sales(snapshot, legacy_rows, rules, as_of=as_of)
    if company_window is not None and snapshot is not None and legacy_rows:
        from stocking_sheet_sync.services.company import resolve_company_sales

        company_source = resolve_company_sales(
            snapshot,
            legacy_rows,
            catalog,
            as_of,
            rules,
            company_window,
            overwrite=new_history is None and sales_config.get("overwrite", False),
        )
    existing_fields = {}
    existing_columns = {}
    if (
        snapshot is not None
        and requested is not None
        and {"sheet_id", "row_count", "column_count", "merges"} <= snapshot.keys()
    ):
        layout = plan_market_layout(
            snapshot, sales_config, layout_rules, recent_only=True, forecast=True
        )
        existing_columns = {
            (f["platform"], f["metric"]): f["source_column"]
            for f in layout["target_fields"]
            if f["source_column"]
        }
        existing_fields = {
            (
                field["platform"],
                {"sales": "current", "previous": "previous", "future": "historical_future"}[
                    field["metric"]
                ],
            ): field["source_column"]
            for field in layout["target_fields"]
            if field["metric"] in {"sales", "previous", "future"} and field["source_column"]
        }
    sku_styles = defaultdict(set)
    for record in catalog:
        sku_styles[record["sku"]].add(record["style"])
    groups = []
    for style in styles:
        LOG.debug("开始款式预测试算：style=%s as_of=%s", style, as_of)
        records = [r for r in catalog if r["style"] == style]
        skus = sorted({r["sku"] for r in records if isinstance(r["sku"], str) and r["sku"]})
        group = {"style": style, "skus": skus, "catalog": records, "issues": [], "platforms": []}
        history_only = new_history is not None and is_new(style)
        if history_only:
            group.update(history_only=True, history_enabled=new_history)
        groups.append(group)
        if requested is not None:
            for row in requested:
                if str(row["style"]) == style and row["issues"]:
                    group["issues"].append(f"{row['sku']}: " + ",".join(row["issues"]))
        match = pattern.match(style)
        if not history_only and (
            not match
            or not match["year"].isdigit()
            or int(match["year"]) >= (layout_rules["layout"]["new_year"])
        ):
            group["issues"].append("not_legacy_style")
        if not records:
            group["issues"].append("style_not_found")
        if any(len(sku_styles[sku]) > 1 for sku in skus):
            group["issues"].append("sku_assigned_to_multiple_styles")
        if len(skus) != len(records):
            group["issues"].append("catalog_identity_or_labels_conflict")
        if any(not r.get("name") or not r.get("spec") for r in records):
            group["issues"].append("catalog_identity_incomplete")
        if not history_only:
            try:
                window = forecast_window(
                    as_of, [r["labels"] for r in records], rules, deadline=forecast_deadline
                )
                group["window"] = {key: str(value) for key, value in window.items()}
            except ValueError as error:
                group["issues"].append(str(error))
        if group["issues"]:
            group["status"] = "needs_review"
            LOG.warning("款式主数据待核对：style=%s issues=%s", style, group["issues"])
            continue
        if history_only and not new_history:
            group["status"] = "disabled"
            continue
        for platform in sales_config["platforms"]:
            pid = platform["id"]
            if (
                sales_config.get("selected_platforms")
                and pid not in sales_config["selected_platforms"]
            ):
                continue
            item = {"platform": pid, "status": "needs_review", "issues": [], "sources": {}}
            group["platforms"].append(item)
            if sales_config.get("incremental") and snapshot is not None and requested:
                from stocking_sheet_sync.domain.sheets.incremental import fill_state

                item["fill_state"] = fill_state(
                    snapshot,
                    [r for r in requested if r["style"] == style],
                    {metric: col for (p, metric), col in existing_columns.items() if p == pid},
                    forecast=not history_only,
                    overwrite=sales_config.get("overwrite", False),
                    history=history_only or legacy_history,
                )
                LOG.info("%s｜%s：%s", style, platform.get("name", pid), item["fill_state"])
                if item["fill_state"] == "已完整跳过":
                    item.update(status="ready", preserved=True, inputs={})
                    continue
            if history_only:
                try:
                    source = reader.sales(platform, skus, as_of)
                    item["sources"]["current"] = source
                    item["inputs"] = {
                        "current": quantities(
                            source, skus, absent_is_zero=platform["kind"] == "detail"
                        )
                    }
                    item["status"] = "ready"
                except (ValueError, RuntimeError) as error:
                    item["issues"].append(f"current: {error}")
                continue
            data = {}
            for key, start, stop in (
                ("current", window["current_start"], window["current_end"]),
                ("previous", window["previous_start"], window["previous_end"]),
                ("historical_future", window["history_start"], window["history_end"]),
            ):
                try:
                    daily = sources.get("daily", {}).get(pid)
                    selected = dict(daily or platform)
                    if key in {"current", "previous"} and platform.get("summary"):
                        selected.update(
                            summary=platform["summary"], summary_metric=key, summary_as_of=as_of
                        )
                    source = (
                        reader.daily_window(selected, skus, start, stop)
                        if daily
                        else reader.sales_window(selected, skus, start, stop)
                    )
                    missing = set(source.get("missing_dates", []))
                    if (
                        key == "historical_future"
                        and not daily
                        and platform["kind"] == "detail"
                        and source.get("issues") == ["incomplete_daily_coverage"]
                        and missing
                        and missing <= set((zero_shipment_dates or {}).get(pid, []))
                    ):
                        source = {
                            **source,
                            "original_issues": list(source["issues"]),
                            "issues": [],
                            "business_approved_zero_dates": sorted(missing),
                        }
                    item["sources"][key] = source
                    data[key] = quantities(
                        source, skus, absent_is_zero=not daily and platform["kind"] == "detail"
                    )
                except (ValueError, RuntimeError) as error:
                    if snapshot is not None and requested is not None and existing_fields:
                        try:
                            data[key] = sheet_history_quantities(
                                snapshot,
                                requested,
                                existing_fields,
                                group,
                                pid,
                                key,
                                layout_rules,
                                sales_config["matching"]["header_rows"],
                            )
                            item.setdefault("input_origins", {})[key] = "sheet"
                            LOG.info(
                                "历史窗口使用表内已有数量：style=%s platform=%s window=%s skus=%d",
                                style,
                                pid,
                                key,
                                len(data[key]),
                            )
                        except ValueError as sheet_error:
                            item["issues"].append(f"{key}: {error}；{sheet_error}")
                    else:
                        item["issues"].append(f"{key}: {error}")
            if snapshot:
                future_col = existing_columns.get((pid, "future"))
                if future_col:
                    header = (
                        snapshot["cells"]
                        .get(f"{future_col}{sales_config['matching']['header_rows']}", {})
                        .get("value", "")
                    )
                    start, end = window["history_start"], window["history_end"] - timedelta(days=1)
                    period = f"{start:%y}.{start.month}.{start.day}-{end:%y}.{end.month}.{end.day}"
                    has_old = any(
                        snapshot["cells"].get(f"{future_col}{r['row']}", {}).get("formula")
                        or snapshot["cells"].get(f"{future_col}{r['row']}", {}).get("value")
                        not in (None, "")
                        for r in requested or []
                    )
                    if has_old and period not in re.findall(
                        r"\d{2}\.\d+\.\d+-\d{2}\.\d+\.\d+", normalize_text(header)
                    ):
                        item["history_conflicts"] = [f"后续周期表头与基准日不一致：{header}"]
            item["inputs"] = data
            if not item["issues"]:
                fallback = rules["fallback"]
                previous_total = sum(data["previous"].values())
                if previous_total < rules["previous_sales_below"]:
                    item["status"] = "manual"
                    item["issues"].append("previous_sales_base_low")
                else:
                    use_company = (
                        len(skus) < fallback["sku_count_below"]
                        and sum(data["current"].values()) < fallback["sales_below"]
                    )
                    company = None
                    if use_company:
                        company_rows = [r for r in company_source["rows"] if r["sku"] in skus]
                        if (
                            company_source["status"] in {"available", "partial"}
                            and len(company_rows) == len(skus)
                            and all(r["quantity"] is not None for r in company_rows)
                        ):
                            company = {r["sku"]: r["quantity"] for r in company_rows}
                        if company is None or sum(company.values()) == 0:
                            item["status"] = "manual"
                            item["issues"].append("company_recent_sales_unavailable")
                    if item["status"] != "manual":
                        try:
                            trend = {}
                            daily = sources.get("daily", {}).get(pid)
                            selected = {
                                k: v
                                for k, v in (daily or platform).items()
                                if k
                                not in {
                                    "summary",
                                    "summary_metric",
                                    "summary_as_of",
                                    "rolling_fields",
                                }
                            }
                            for period, end in (
                                ("current", window["current_end"]),
                                ("previous", window["previous_end"]),
                            ):
                                for days in (15, 7):
                                    key = f"{period}_{days}"
                                    source = (
                                        reader.daily_window(
                                            selected, skus, end - timedelta(days=days), end
                                        )
                                        if daily
                                        else reader.sales_window(
                                            selected, skus, end - timedelta(days=days), end
                                        )
                                    )
                                    item["sources"][key] = source
                                    trend[key] = sum(
                                        quantities(
                                            source,
                                            skus,
                                            absent_is_zero=not daily
                                            and platform["kind"] == "detail",
                                        ).values()
                                    )
                            item["forecast"] = allocate_forecast(
                                data["current"],
                                previous_total,
                                sum(data["historical_future"].values()),
                                company,
                                rules,
                                trend,
                            )
                            item["status"] = "ready"
                            LOG.info(
                                "趋势预测完成：style=%s platform=%s "
                                "current_trend=%s previous_trend=%s multiplier=%s",
                                style,
                                pid,
                                item["forecast"]["current_trend"],
                                item["forecast"]["previous_trend"],
                                item["forecast"]["final_multiplier"],
                            )
                        except (ValueError, RuntimeError) as error:
                            item["issues"].append(str(error))
            log_platform_result(style, platform.get("name", pid), item)
        statuses = {p["status"] for p in group["platforms"]}
        group["status"] = (
            "needs_review"
            if "needs_review" in statuses
            else "manual"
            if "manual" in statuses
            else "ready"
        )
    summary = Counter(p["status"] for g in groups for p in g["platforms"])
    return {
        "as_of": str(as_of),
        "mode": "read_only_requested_skus"
        if requested is not None
        else "read_only_whole_style_trial",
        "company_source": company_source,
        "groups": groups,
        "summary": {
            "styles": len(groups),
            "styles_needing_review": sum(g["status"] == "needs_review" for g in groups),
            "styles_manual": sum(g["status"] == "manual" for g in groups),
            "platform_results": sum(summary.values()),
            **summary,
        },
    }


def write_forecast_report(output: Path, report: dict) -> None:
    """将 report 的全部证据及SKU结果保存至 output，返回空值。"""
    output.mkdir(parents=True, exist_ok=True)
    (output / "forecast.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    columns = [
        "style",
        "platform",
        "sku",
        "status",
        "current",
        "previous",
        "historical_future",
        "share_source",
        "share",
        "rounded",
        "adjustment",
        "forecast",
        "issues",
    ]
    with (output / "forecast.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for group in report["groups"]:
            for platform in group["platforms"] or [{"platform": "", "status": "needs_review"}]:
                forecast = platform.get("forecast", {})
                for sku in group["skus"] or [""]:
                    result = forecast.get("rows", {}).get(sku, {})
                    writer.writerow(
                        {
                            "style": group["style"],
                            "platform": platform["platform"],
                            "sku": sku,
                            "status": platform["status"],
                            **{
                                key: platform.get("inputs", {}).get(key, {}).get(sku)
                                for key in ("current", "previous", "historical_future")
                            },
                            "share_source": forecast.get("share_source"),
                            "share": result.get("share"),
                            "rounded": result.get("rounded"),
                            "adjustment": result.get("adjustment"),
                            "forecast": result.get("quantity"),
                            "issues": ";".join([*group["issues"], *platform.get("issues", [])]),
                        }
                    )
    LOG.debug("预测试算报告已保存：output=%s summary=%s", output, report["summary"])
