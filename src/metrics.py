"""Aggregate daily ecommerce data and calculate ratios from group totals."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from math import isfinite, nan
from operator import index
from typing import Any

import pandas as pd

from src.config import COUNT_MAX_VALUE, INVENTORY_ENTITY_KEY

GROUP_DIMENSIONS: tuple[str, ...] = (
    "date",
    "marketplace",
    "country",
    "sku",
)

FLOW_COUNT_MEASURES: tuple[str, ...] = (
    "impressions",
    "clicks",
    "orders",
    "units_sold",
    "refunds",
)

MONEY_MEASURES: tuple[str, ...] = (
    "sales",
    "ad_spend",
)

BASE_MEASURES: tuple[str, ...] = (
    "impressions",
    "clicks",
    "orders",
    "units_sold",
    "sales",
    "ad_spend",
    "refunds",
    "inventory",
)

DERIVED_METRICS: tuple[str, ...] = (
    "ctr",
    "cvr",
    "aov",
    "cpc",
    "cpa",
    "roas",
    "refund_rate",
    "gmv",
)

RATIO_METRICS: tuple[str, ...] = DERIVED_METRICS[:-1]

METRIC_INPUT_COLUMNS: tuple[str, ...] = (
    *GROUP_DIMENSIONS,
    *BASE_MEASURES,
)


class MetricsCalculationError(Exception):
    """A stable failure raised at the Metrics Engine interface boundary."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def safe_divide(numerator: int | float, denominator: int | float) -> float:
    """Return a raw ratio, using NaN for a zero or missing denominator."""

    if pd.isna(numerator) or pd.isna(denominator) or denominator == 0:
        return nan

    result = numerator / denominator
    if not isfinite(float(result)):
        raise MetricsCalculationError(
            "NON_FINITE_METRIC_RESULT",
            "指标计算产生了非有限结果。",
        )
    return float(result)


def _normalize_group_by(
    group_by: str | Sequence[str] | None,
) -> tuple[str, ...]:
    if group_by is None:
        return ()
    if isinstance(group_by, str):
        dimensions = (group_by,)
    elif isinstance(group_by, Sequence) and not isinstance(
        group_by, (bytes, bytearray)
    ):
        dimensions = tuple(group_by)
    else:
        raise MetricsCalculationError(
            "INVALID_GROUP_BY",
            "group_by 必须是维度名称、有序维度序列或 None。",
        )

    if not dimensions:
        return ()
    if any(not isinstance(item, str) for item in dimensions):
        raise MetricsCalculationError(
            "INVALID_GROUP_BY",
            "group_by 必须是维度名称、有序维度序列或 None。",
        )
    if len(set(dimensions)) != len(dimensions):
        raise MetricsCalculationError(
            "INVALID_GROUP_BY",
            "group_by 不允许包含重复维度。",
        )

    invalid = [item for item in dimensions if item not in GROUP_DIMENSIONS]
    if invalid:
        allowed = ", ".join(GROUP_DIMENSIONS)
        raise MetricsCalculationError(
            "INVALID_GROUP_BY",
            f"不支持的 group_by 维度：{', '.join(invalid)}。允许维度：{allowed}。",
        )
    return dimensions


def _ensure_metric_input_columns(dataframe: pd.DataFrame) -> None:
    missing = [
        column for column in METRIC_INPUT_COLUMNS if column not in dataframe.columns
    ]
    if missing:
        raise MetricsCalculationError(
            "MISSING_METRIC_INPUT_COLUMN",
            f"缺少指标计算必需字段：{', '.join(missing)}。",
        )


def _group_positions(
    dataframe: pd.DataFrame,
    dimensions: tuple[str, ...],
) -> list[tuple[tuple[Any, ...], list[int]]]:
    if not dimensions:
        return [((), list(range(len(dataframe))))]

    groups: dict[tuple[Any, ...], list[int]] = {}
    dimension_values = [dataframe[column].tolist() for column in dimensions]
    for position, values in enumerate(zip(*dimension_values)):
        groups.setdefault(tuple(values), []).append(position)

    try:
        ordered_keys = sorted(groups)
    except TypeError as exc:
        raise MetricsCalculationError(
            "INVALID_METRIC_INPUT_VALUE",
            "分组维度包含无法稳定排序的值；Metrics Engine 只接受 Validator 输出。",
        ) from exc
    return [(key, groups[key]) for key in ordered_keys]


def _count_as_python_int(value: Any, field_name: str) -> int:
    try:
        parsed = index(value)
    except TypeError as exc:
        raise MetricsCalculationError(
            "INVALID_METRIC_INPUT_VALUE",
            f"字段 {field_name} 不是已验证的整数值。",
        ) from exc
    if parsed < 0:
        raise MetricsCalculationError(
            "INVALID_METRIC_INPUT_VALUE",
            f"字段 {field_name} 不是已验证的非负整数值。",
        )
    return parsed


def _sum_counts(
    values: Sequence[Any],
    field_name: str,
    group_key: tuple[Any, ...],
) -> int:
    total = 0
    for value in values:
        total += _count_as_python_int(value, field_name)
        if total > COUNT_MAX_VALUE:
            raise MetricsCalculationError(
                "COUNT_AGGREGATION_OVERFLOW",
                (
                    f"字段 {field_name} 的聚合结果超出 Int64 上限 "
                    f"{COUNT_MAX_VALUE}；group={group_key!r}。"
                ),
            )
    return total


def _sum_count_field(
    columns: dict[str, pd.api.extensions.ExtensionArray],
    positions: Sequence[int],
    field_name: str,
    group_key: tuple[Any, ...],
) -> int:
    series = columns[field_name]
    return _sum_counts(
        [series[position] for position in positions],
        field_name,
        group_key,
    )


def _sum_money_field(
    columns: dict[str, pd.api.extensions.ExtensionArray],
    positions: Sequence[int],
    field_name: str,
    group_key: tuple[Any, ...],
) -> float:
    total = Decimal(0)
    series = columns[field_name]
    for position in positions:
        value = series[position]
        if field_name == "ad_sales" and pd.isna(value):
            return nan
        try:
            parsed = float(value)
        except (TypeError, ValueError) as exc:
            raise MetricsCalculationError(
                "INVALID_METRIC_INPUT_VALUE",
                f"字段 {field_name} 不是已验证的金额值。",
            ) from exc
        if not isfinite(parsed):
            raise MetricsCalculationError(
                "INVALID_METRIC_INPUT_VALUE",
                f"字段 {field_name} 不是有限金额值。",
            )
        # Add decimal amounts before converting the total to the public float dtype.
        total += Decimal(str(parsed))

    amount = float(total)
    if not isfinite(amount):
        raise MetricsCalculationError(
            "MONEY_AGGREGATION_OVERFLOW",
            f"字段 {field_name} 的聚合结果不是有限值；group={group_key!r}。",
        )
    return amount


def _aggregate_inventory(
    columns: dict[str, pd.api.extensions.ExtensionArray],
    positions: Sequence[int],
    dimensions: tuple[str, ...],
    group_key: tuple[Any, ...],
) -> tuple[int, str | None]:
    if "date" in dimensions:
        return _sum_count_field(columns, positions, "inventory", group_key), None

    latest_by_entity: dict[tuple[Any, ...], tuple[Any, Any]] = {}
    for position in positions:
        entity_key = tuple(
            columns[column][position] for column in INVENTORY_ENTITY_KEY
        )
        current_date = columns["date"][position]
        existing = latest_by_entity.get(entity_key)
        try:
            is_latest = existing is None or current_date > existing[0]
        except TypeError as exc:
            raise MetricsCalculationError(
                "INVALID_METRIC_INPUT_VALUE",
                "date 不是可比较的 Python datetime.date 值。",
            ) from exc
        if is_latest:
            latest_by_entity[entity_key] = (
                current_date,
                columns["inventory"][position],
            )

    total = _sum_counts(
        [snapshot[1] for snapshot in latest_by_entity.values()],
        "inventory",
        group_key,
    )
    dates = [snapshot[0] for snapshot in latest_by_entity.values()]
    oldest, newest = min(dates), max(dates)
    return total, str(newest) if oldest == newest else f"{oldest} – {newest}"


def _empty_metrics_dataframe(
    dataframe: pd.DataFrame,
    dimensions: tuple[str, ...],
) -> pd.DataFrame:
    columns: dict[str, pd.Series] = {
        dimension: pd.Series(dtype=dataframe[dimension].dtype)
        for dimension in dimensions
    }
    for column in (*FLOW_COUNT_MEASURES, "inventory"):
        columns[column] = pd.Series(dtype="Int64")
    for column in (*MONEY_MEASURES, "gmv"):
        columns[column] = pd.Series(dtype="Float64")
    for column in RATIO_METRICS:
        columns[column] = pd.Series(dtype="float64")
    if "date" not in dimensions:
        columns["inventory_as_of"] = pd.Series(dtype="string")
    if "ad_sales" in dataframe:
        columns["ad_sales"] = pd.Series(dtype="Float64")
        columns["ad_roas"] = pd.Series(dtype="float64")
    return pd.DataFrame(columns).loc[:, _output_columns(dataframe, dimensions)]


def _output_columns(dataframe: pd.DataFrame, dimensions: tuple[str, ...]) -> list[str]:
    columns = [*dimensions, *BASE_MEASURES, *DERIVED_METRICS]
    if "date" not in dimensions:
        columns.append("inventory_as_of")
    if "ad_sales" in dataframe:
        columns.extend(["ad_sales", "ad_roas"])
    return columns


def _build_metrics_dataframe(
    dataframe: pd.DataFrame,
    dimensions: tuple[str, ...],
    records: list[dict[str, Any]],
) -> pd.DataFrame:
    output_columns = _output_columns(dataframe, dimensions)
    result = pd.DataFrame.from_records(records, columns=output_columns)
    for dimension in dimensions:
        result[dimension] = pd.Series(
            result[dimension].tolist(),
            index=result.index,
            dtype=dataframe[dimension].dtype,
        )
    for column in (*FLOW_COUNT_MEASURES, "inventory"):
        result[column] = pd.Series(
            result[column].tolist(),
            index=result.index,
            dtype="Int64",
        )
    for column in (*MONEY_MEASURES, "gmv"):
        result[column] = pd.Series(
            result[column].tolist(),
            index=result.index,
            dtype="Float64",
        )
    for column in RATIO_METRICS:
        result[column] = pd.Series(
            result[column].tolist(),
            index=result.index,
            dtype="float64",
        )
    if "ad_sales" in result:
        result["ad_sales"] = result["ad_sales"].astype("Float64")
        result["ad_roas"] = result["ad_roas"].astype("float64")
    return result.loc[:, output_columns]


def _calculate_metrics(
    dataframe: pd.DataFrame,
    group_by: str | Sequence[str] | None = None,
) -> pd.DataFrame:
    if not isinstance(dataframe, pd.DataFrame):
        raise MetricsCalculationError(
            "INVALID_METRIC_INPUT",
            "dataframe 必须是 pandas.DataFrame。",
        )

    dimensions = _normalize_group_by(group_by)
    _ensure_metric_input_columns(dataframe)
    if dataframe.empty:
        return _empty_metrics_dataframe(dataframe, dimensions)

    # Read nullable arrays once, preserving integer precision and positional access.
    columns = {name: dataframe[name].array for name in METRIC_INPUT_COLUMNS}
    if "ad_sales" in dataframe:
        columns["ad_sales"] = dataframe["ad_sales"].array
    records: list[dict[str, Any]] = []
    for group_key, positions in _group_positions(dataframe, dimensions):
        record: dict[str, Any] = dict(zip(dimensions, group_key))
        for field_name in FLOW_COUNT_MEASURES:
            record[field_name] = _sum_count_field(
                columns,
                positions,
                field_name,
                group_key,
            )
        for field_name in MONEY_MEASURES:
            record[field_name] = _sum_money_field(
                columns,
                positions,
                field_name,
                group_key,
            )
        record["inventory"], record["inventory_as_of"] = _aggregate_inventory(
            columns,
            positions,
            dimensions,
            group_key,
        )

        record["ctr"] = safe_divide(record["clicks"], record["impressions"])
        record["cvr"] = safe_divide(record["orders"], record["clicks"])
        record["aov"] = safe_divide(record["sales"], record["orders"])
        record["cpc"] = safe_divide(record["ad_spend"], record["clicks"])
        record["cpa"] = safe_divide(record["ad_spend"], record["orders"])
        # Legacy export key: total sales / spend (MER), independent of attribution.
        record["roas"] = safe_divide(record["sales"], record["ad_spend"])
        if "ad_sales" in columns:
            record["ad_sales"] = _sum_money_field(columns, positions, "ad_sales", group_key)
            record["ad_roas"] = safe_divide(record["ad_sales"], record["ad_spend"])
        record["refund_rate"] = safe_divide(
            record["refunds"], record["orders"]
        )
        record["gmv"] = record["sales"]
        records.append(record)

    return _build_metrics_dataframe(dataframe, dimensions, records)


def calculate_metrics(
    dataframe: pd.DataFrame,
    group_by: str | Sequence[str] | None = None,
) -> pd.DataFrame:
    """Aggregate a Validator Clean DataFrame into base and derived metrics.

    ``group_by=None`` or an empty sequence returns one overall row for non-empty
    input. A string or ordered sequence can select any combination of the four
    formal dimensions: date, marketplace, country, and sku.
    """

    try:
        return _calculate_metrics(dataframe, group_by)
    except MetricsCalculationError:
        raise
    except (TypeError, ValueError, OverflowError) as exc:
        raise MetricsCalculationError(
            "INVALID_METRIC_INPUT_VALUE",
            "输入包含不符合 Validator Clean DataFrame 契约的值。",
        ) from exc
