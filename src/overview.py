"""Whole-period operating figures, independent of the selected detail grain."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import pandas as pd

from src.config import (
    DEFAULT_THRESHOLDS, Thresholds,
    CLICKS_WITHOUT_ORDERS, HIGH_IMPRESSIONS_LOW_CTR, HIGH_REFUND_RATE,
    INVENTORY_ENTITY_KEY, LOW_AD_ROAS, LOW_CVR, LOW_ROAS, OUT_OF_STOCK,
    SPEND_WITHOUT_ORDERS,
)
from src.diagnostics import diagnose_metrics
from src.metrics import GROUP_DIMENSIONS, calculate_metrics
from src.validator import ValidationResult


PERCENTAGE_COLUMNS: frozenset[str] = frozenset({"ctr", "cvr", "refund_rate"})
WEEKLY_METRICS = ("sales", "ad_spend", "roas", "cvr", "refund_rate")


def ratio_decimals(metric: str, value: float, threshold: float | None = None) -> int:
    """Avoid displaying unequal values as equal to a diagnostic threshold."""
    if threshold is None:
        threshold = getattr(DEFAULT_THRESHOLDS, metric, None)
    if threshold is None or value == threshold:
        return 2
    offset = 2 if metric in PERCENTAGE_COLUMNS else 0
    for places in (2, 4, 6, 8, 10, 12):
        if round(value, places + offset) != threshold:
            return places
    return 14


def format_ratio(metric: str, value: float, threshold: float | None = None) -> str:
    places = ratio_decimals(metric, value, threshold)
    return f"{value:.{places}%}" if metric in PERCENTAGE_COLUMNS else f"{value:.{places}f}x"


@dataclass(frozen=True)
class Overview:
    totals: dict[str, Any]
    period: dict[str, Any]
    dimensions: tuple[str, ...]
    weekly: dict[str, Any]
    priorities: list[dict[str, Any]]
    thresholds: Thresholds


def _weekly_comparison(data: pd.DataFrame, end: date, days: int) -> dict[str, Any]:
    """Compare like-for-like seven-day windows only when every site SKU is present."""
    if days < 14:
        return {"reason": "有效日期跨度不足 14 天，暂不计算周环比。"}
    start = end - timedelta(days=13)
    recent = data.loc[data["date"] >= start]
    # Validation guarantees at most one record per day and site SKU.
    if not recent.groupby(list(INVENTORY_ENTITY_KEY), sort=False).size().eq(14).all():
        return {"reason": "最近 14 天有站点 SKU 缺少日记录，暂不计算周环比。"}
    boundary = end - timedelta(days=6)
    current = recent["date"] >= boundary
    previous = calculate_metrics(recent.loc[~current]).iloc[0]
    latest = calculate_metrics(recent.loc[current]).iloc[0]
    result: dict[str, Any] = {
        "previous": f"{start} – {boundary - timedelta(days=1)}",
        "current": f"{boundary} – {end}",
    }
    for metric in WEEKLY_METRICS:
        before, after = previous[metric], latest[metric]
        change = None
        if pd.notna(before) and pd.notna(after):
            if metric in ("cvr", "refund_rate"):
                change = (after - before) * 100
            elif before:
                change = (after - before) / before
        result[metric] = (before, after, change)
    return result


PROBLEMS = {
    OUT_OF_STOCK: ("高", "站点断货", "核对可售库存、在途库存和补货时间"),
    HIGH_REFUND_RATE: ("高", "期间退款订单比偏高", "核对原订单日期、退款原因和近期差评"),
    SPEND_WITHOUT_ORDERS: ("高", "广告消耗无订单", "核查广告流量、落地页、价格和结账流程"),
    CLICKS_WITHOUT_ORDERS: ("中", "有点击无订单", "核查商品页、配送限制和结账流程"),
    LOW_CVR: ("中", "转化效率偏低", "核对流量来源、商品页和下单路径"),
    LOW_AD_ROAS: ("中", "广告 ROAS 偏低", "核对广告归因窗口和投放明细"),
    LOW_ROAS: ("中", "综合投产比偏低", "核查总销售额与广告花费的统计范围"),
    HIGH_IMPRESSIONS_LOW_CTR: ("中", "点击率偏低", "检查投放受众、关键词和主图"),
}
_CONVERSION = {SPEND_WITHOUT_ORDERS, CLICKS_WITHOUT_ORDERS, LOW_CVR, LOW_AD_ROAS, LOW_ROAS}


def signal_fact(signal: dict, measures: dict, *, include_base: bool = True) -> str:
    """Describe the cited signal using source counts and the rule's actual threshold."""
    code, evidence = signal["code"], signal["evidence"]
    actual, threshold = signal["actual_value"], signal["threshold"]
    if code == OUT_OF_STOCK:
        site = " / ".join(str(evidence[k]) for k in INVENTORY_ENTITY_KEY if k in evidence)
        return f"{site} · {evidence.get('snapshot_date', '')} 库存为零，期间售出 {evidence['units_sold']} 件"
    if code in (SPEND_WITHOUT_ORDERS, CLICKS_WITHOUT_ORDERS):
        spend = f"花费 ${evidence['ad_spend']:,.2f}，" if code == SPEND_WITHOUT_ORDERS else ""
        return f"{spend}{evidence['clicks']:,} 次点击，关联订单为零"
    metric = signal["metric"]
    ratios = f"{format_ratio(metric, actual, threshold)}，阈值 {format_ratio(metric, threshold)}"
    if code == HIGH_REFUND_RATE:
        places = ratio_decimals(metric, actual, threshold)
        return (f"{measures['refunds']:,} 笔退款 / {measures['orders']:,} 笔关联订单，"
                f"期间退款订单比 {ratios}，高出 {(actual-threshold)*100:.{places}f} 个百分点")
    if code in (LOW_CVR, HIGH_IMPRESSIONS_LOW_CTR):
        field, name = ("clicks", "次点击") if code == LOW_CVR else ("impressions", "次曝光")
        base = f"{evidence[field]:,} {name}，" if include_base else ""
        return f"{base}{metric.upper()} {ratios}"
    label = "广告 ROAS" if code == LOW_AD_ROAS else "MER"
    spend = f"花费 ${measures['ad_spend']:,.2f}，" if include_base else ""
    return f"{spend}{label} {ratios}"


def _priorities(metrics: pd.DataFrame, diagnostics: pd.DataFrame) -> list[dict[str, Any]]:
    if diagnostics.empty:
        return []
    by_sku = metrics.set_index("sku").to_dict("index")
    groups: dict[tuple, list[dict]] = {}
    for signal in diagnostics.to_dict("records"):
        code = signal["code"]
        family = "conversion" if code in _CONVERSION else code
        site = signal["evidence"]
        group = (signal["sku"], family, site.get("marketplace"), site.get("country"))
        groups.setdefault(group, []).append(signal)

    def rank(group: list[dict]) -> tuple:
        first = group[0]
        row = by_sku[first["sku"]]
        return (PROBLEMS[first["code"]][0] != "高", -row["ad_spend"], -row["sales"], first["sku"])

    order = {code: i for i, code in enumerate(PROBLEMS)}
    for group in groups.values():
        group.sort(key=lambda signal: order[signal["code"]])
    tasks = []
    for group in sorted(groups.values(), key=rank):
        primary = group[0]
        sku = primary["sku"]
        priority, title, check = PROBLEMS[primary["code"]]
        tasks.append({
            "priority": priority, "sku": sku, "issue": title,
            "fact": signal_fact(primary, by_sku[sku]), "check": check,
            "codes": tuple(item["code"] for item in group),
        })
    return tasks


def build_overview(
    validation: ValidationResult, metrics: pd.DataFrame, diagnostics: pd.DataFrame, thresholds: Thresholds,
) -> Overview:
    data = validation.clean_data
    dimensions = tuple(key for key in metrics if key in GROUP_DIMENSIONS)
    overall = calculate_metrics(data) if dimensions else metrics
    start, end = data["date"].min(), data["date"].max()
    days = (end - start).days + 1
    observed = data["date"].nunique()
    period = {
        "start": start.isoformat(), "end": end.isoformat(),
        "calendar_days": days, "observed_days": observed,
        "day_coverage": observed / days,
        "valid_row_rate": len(data) / validation.report.total_rows,
        "sku_count": data["sku"].nunique(),
    }
    if dimensions == ("sku",):
        products, signals = metrics, diagnostics
    else:
        products = calculate_metrics(data, group_by="sku")
        signals = diagnose_metrics(products, clean_data=data, thresholds=thresholds)
    period["affected_skus"] = signals["sku"].nunique()
    period["sku_signals"] = len(signals)
    return Overview(
        overall.iloc[0].to_dict(), period, dimensions, _weekly_comparison(data, end, days),
        _priorities(products, signals), thresholds,
    )
