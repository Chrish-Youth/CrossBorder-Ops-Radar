"""Validate daily SKU records before aggregation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from math import isfinite
import re
from typing import Any, Literal

import pandas as pd

from src.config import (
    BUSINESS_KEY_COLUMNS,
    COUNT_MAX_VALUE,
    COUNT_MIN_VALUE,
    DATE_COLUMN,
    DATE_FORMAT,
    EXPORT_METADATA_COLUMNS,
    FLOAT_COLUMNS,
    INTEGER_COLUMNS,
    INVENTORY_ENTITY_KEY,
    OPTIONAL_COLUMNS,
    REQUIRED_COLUMNS,
    STRING_COLUMNS,
)

ValidationLevel = Literal["Fatal", "Error", "Warning"]


@dataclass(frozen=True)
class ValidationIssue:
    """One machine-readable and human-readable validation finding."""

    level: ValidationLevel
    code: str
    row: int | None
    field: str | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationReport:
    """Summary and issue lists for one validation run.

    ``warning_rows`` counts distinct source rows with warnings, including an exact
    duplicate row that is removed by the explicit deduplication rule.
    """

    total_rows: int
    valid_rows: int = 0
    excluded_rows: int = 0
    warning_rows: int = 0
    fatal_errors: list[ValidationIssue] = field(default_factory=list)
    errors: list[ValidationIssue] = field(default_factory=list)
    warnings: list[ValidationIssue] = field(default_factory=list)

    @property
    def issues(self) -> list[ValidationIssue]:
        return [*self.fatal_errors, *self.errors, *self.warnings]

    @property
    def has_fatal_errors(self) -> bool:
        return bool(self.fatal_errors)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_rows": self.total_rows,
            "valid_rows": self.valid_rows,
            "excluded_rows": self.excluded_rows,
            "warning_rows": self.warning_rows,
            "fatal_errors": [issue.to_dict() for issue in self.fatal_errors],
            "errors": [issue.to_dict() for issue in self.errors],
            "warnings": [issue.to_dict() for issue in self.warnings],
        }


@dataclass(frozen=True)
class ValidationResult:
    """Clean rows plus the complete validation report."""

    clean_data: pd.DataFrame
    report: ValidationReport


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _strict_date(value: Any) -> date | None:
    if isinstance(value, pd.Timestamp):
        if pd.isna(value) or value.tzinfo is not None or value.time() != time.min:
            return None
        return value.date()
    if isinstance(value, datetime):
        if value.tzinfo is not None or value.time() != time.min:
            return None
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value
    ):
        return None
    try:
        return datetime.strptime(value, DATE_FORMAT).date()
    except ValueError:
        return None


def _parse_count(value: Any) -> tuple[int | None, str | None]:
    if pd.api.types.is_bool(value):
        return None, "INVALID_NUMERIC_VALUE"
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None, "INVALID_NUMERIC_VALUE"

    if not number.is_finite() or number != number.to_integral_value():
        return None, "INVALID_NUMERIC_VALUE"
    if number < COUNT_MIN_VALUE:
        return None, "NEGATIVE_VALUE"
    if number > COUNT_MAX_VALUE:
        return None, "INTEGER_OUT_OF_RANGE"
    return int(number), None


def _is_scalar_missing(value: Any) -> bool:
    try:
        missing = pd.isna(value)
    except (TypeError, ValueError):
        return False
    if not pd.api.types.is_scalar(missing):
        return False
    try:
        return bool(missing)
    except (TypeError, ValueError):
        return False


def _raw_values_equal(left: Any, right: Any) -> bool:
    """Compare raw scalar or container values without requiring hashability."""

    if left is right:
        return True

    if isinstance(left, dict) or isinstance(right, dict):
        if not isinstance(left, dict) or not isinstance(right, dict):
            return False
        if left.keys() != right.keys():
            return False
        return all(_raw_values_equal(left[key], right[key]) for key in left)

    sequence_types = (list, tuple)
    if isinstance(left, sequence_types) or isinstance(right, sequence_types):
        if type(left) is not type(right) or len(left) != len(right):
            return False
        return all(
            _raw_values_equal(left_item, right_item)
            for left_item, right_item in zip(left, right)
        )

    set_types = (set, frozenset)
    if isinstance(left, set_types) or isinstance(right, set_types):
        if type(left) is not type(right):
            return False
        try:
            return bool(left == right)
        except (TypeError, ValueError):
            return False

    left_missing = _is_scalar_missing(left)
    right_missing = _is_scalar_missing(right)
    if left_missing or right_missing:
        return left_missing and right_missing

    try:
        equal = left == right
    except (TypeError, ValueError):
        return False
    if not pd.api.types.is_scalar(equal):
        return False
    try:
        return bool(equal)
    except (TypeError, ValueError):
        return False


def _exact_duplicate_positions(dataframe: pd.DataFrame) -> set[int]:
    """Return duplicate row positions, with a safe path for container values."""

    rows = list(dataframe.itertuples(index=False, name=None))
    requires_safe_comparison = False
    for row in rows:
        for value in row:
            try:
                hash(value)
            except TypeError:
                requires_safe_comparison = True
                break
        if requires_safe_comparison:
            break

    if not requires_safe_comparison:
        duplicate_mask = dataframe.duplicated(keep="first")
        return {
            int(position) for position in duplicate_mask.index[duplicate_mask]
        }

    duplicate_positions: set[int] = set()
    representative_positions: list[int] = []
    for position, row in enumerate(rows):
        is_duplicate = any(
            len(row) == len(rows[representative])
            and all(
                _raw_values_equal(left, right)
                for left, right in zip(row, rows[representative])
            )
            for representative in representative_positions
        )
        if is_duplicate:
            duplicate_positions.add(position)
        else:
            representative_positions.append(position)
    return duplicate_positions


def _validate_headers(dataframe: pd.DataFrame, report: ValidationReport) -> pd.DataFrame:
    """Check all collisions, but rename only recognized business fields."""
    normalized = pd.Index([
        name.strip().lower() if isinstance(name, str) else name
        for name in dataframe.columns
    ])
    duplicates = normalized[normalized.duplicated()].unique()
    for name in duplicates:
        report.fatal_errors.append(ValidationIssue(
            level="Fatal",
            code="DUPLICATE_COLUMN",
            row=1,
            field=str(name),
            message=f"表头重复：{name}。请检查同名列、大小写及首尾空格。",
        ))
    for name in REQUIRED_COLUMNS:
        if name not in normalized:
            report.fatal_errors.append(ValidationIssue(
                level="Fatal",
                code="MISSING_REQUIRED_COLUMN",
                row=None,
                field=name,
                message=f"缺少必填字段：{name}。",
            ))
    renames = {}
    for original, name in zip(dataframe.columns, normalized):
        if not isinstance(original, str) or original == name:
            continue
        if name in (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS) and name not in duplicates:
            renames[original] = name
            report.warnings.append(ValidationIssue(
                level="Warning",
                code="NORMALIZED_COLUMN",
                row=1,
                field=name,
                message=f"已将表头 {original!r} 规范为 {name}。",
            ))
    return dataframe.rename(columns=renames) if renames else dataframe


def _validate_currency(dataframe: pd.DataFrame, report: ValidationReport) -> None:
    if "currency" not in dataframe.columns:
        return
    codes = dataframe["currency"].map(
        lambda value: "" if _is_missing(value) else str(value).strip().upper()
    )
    currencies = set(codes) - {""}
    if len(currencies) > 1:
        report.fatal_errors.append(ValidationIssue(
            "Fatal", "MIXED_CURRENCY", None, "currency",
            "文件包含多种币种，请先将所有金额统一换算为 USD。",
        ))
    elif currencies and currencies != {"USD"}:
        report.fatal_errors.append(ValidationIssue(
            "Fatal", "UNSUPPORTED_CURRENCY", None, "currency",
            "仅支持 USD，请先换算销售额、广告花费和广告归因销售额。",
        ))
    for position, code in enumerate(codes, start=2):
        if not code:
            report.fatal_errors.append(ValidationIssue(
                "Fatal", "MISSING_CURRENCY", position, "currency",
                "已提供币种列，请补全该行币种后再汇总。",
            ))


def _normalized_duplicates(
    raw: pd.DataFrame, work: pd.DataFrame, candidates: list[int],
) -> set[int]:
    """Compare repeated keys only. Preserve exact money digits and unknown dimensions."""
    if not candidates:
        return set()
    comparable = work.loc[candidates].drop(columns=list(EXPORT_METADATA_COLUMNS), errors="ignore")
    for name in (*FLOAT_COLUMNS, "ad_sales"):
        if name in comparable:
            comparable[name] = [
                Decimal(str(raw.at[i, name])) if pd.notna(work.at[i, name]) else raw.at[i, name]
                for i in candidates
            ]
    duplicates = _exact_duplicate_positions(comparable.reset_index(drop=True))
    return {candidates[i] for i in duplicates}


def validate_dataframe(dataframe: pd.DataFrame) -> ValidationResult:
    """Validate raw input and return analysis-ready rows with structured issues.

    Report row numbers are logical positions including a conceptual header row,
    so the first parsed DataFrame record is row 2 for both CSV and XLSX.
    """

    if not isinstance(dataframe, pd.DataFrame):
        raise TypeError("dataframe 必须是 pandas.DataFrame。")

    total_rows = len(dataframe)
    report = ValidationReport(total_rows=total_rows)
    dataframe = _validate_headers(dataframe, report)
    if not report.has_fatal_errors:
        _validate_currency(dataframe, report)
    if report.has_fatal_errors:
        report.excluded_rows = total_rows
        return ValidationResult(dataframe.iloc[0:0].copy(), report)

    raw_work = dataframe.copy(deep=True).reset_index(drop=True)
    work = raw_work.copy(deep=True)
    if "currency" in work:
        work["currency"] = "USD"
    source_rows = pd.Series(range(2, total_rows + 2), index=work.index)
    errors: list[ValidationIssue] = []
    warnings = report.warnings
    error_positions: set[int] = set()
    warning_positions: set[int] = set()
    invalid_key_positions: set[int] = set()

    def add_issue(
        level: Literal["Error", "Warning"],
        code: str,
        position: int,
        field_name: str | None,
        message: str,
    ) -> None:
        issue = ValidationIssue(
            level=level,
            code=code,
            row=int(source_rows.at[position]),
            field=field_name,
            message=message,
        )
        if level == "Error":
            errors.append(issue)
            error_positions.add(position)
            if field_name in BUSINESS_KEY_COLUMNS:
                invalid_key_positions.add(position)
        else:
            warnings.append(issue)
            warning_positions.add(position)

    missing_masks: dict[str, pd.Series] = {}
    for column in REQUIRED_COLUMNS:
        missing_mask = work[column].map(_is_missing)
        missing_masks[column] = missing_mask
        for position in work.index[missing_mask]:
            add_issue(
                "Error",
                "MISSING_REQUIRED_VALUE",
                int(position),
                column,
                f"必填字段 {column} 为空。",
            )

    for column in STRING_COLUMNS:
        non_missing = ~missing_masks[column]
        work.loc[non_missing, column] = work.loc[non_missing, column].map(
            lambda value: str(value).strip()
        )

    for position, country in work["country"].items():
        if isinstance(country, str) and re.fullmatch("[a-zA-Z]{2,3}", country) and country != country.upper():
            work.at[position, "country"] = country.upper()
            add_issue("Warning", "NORMALIZED_COUNTRY", position, "country", "已将国家或地区代码统一为大写。")

    parsed_dates: list[date | None] = [None] * total_rows
    for position, value in work.loc[~missing_masks[DATE_COLUMN], DATE_COLUMN].items():
        parsed = _strict_date(value)
        if parsed is None:
            add_issue(
                "Error",
                "INVALID_DATE_FORMAT",
                int(position),
                DATE_COLUMN,
                f"日期必须严格使用 YYYY-MM-DD：{value!r}。",
            )
        else:
            parsed_dates[position] = parsed
    work[DATE_COLUMN] = pd.Series(parsed_dates, index=work.index, dtype=object)

    for column in INTEGER_COLUMNS:
        parsed_counts: list[int | None] = [None] * total_rows
        for position, value in work.loc[~missing_masks[column], column].items():
            parsed, error_code = _parse_count(value)
            if error_code is None:
                parsed_counts[position] = parsed
                continue

            if error_code == "INTEGER_OUT_OF_RANGE":
                message = (
                    f"字段 {column} 超出 Int64 非负整数范围 "
                    f"{COUNT_MIN_VALUE}..{COUNT_MAX_VALUE}：{value!r}。"
                )
            elif error_code == "NEGATIVE_VALUE":
                message = f"字段 {column} 不允许为负数：{value!r}。"
            else:
                message = (
                    f"字段 {column} 必须是可转换的整数：{value!r}。"
                )
            add_issue(
                "Error",
                error_code,
                int(position),
                column,
                message,
            )
        work[column] = pd.array(parsed_counts, dtype="Int64")

    money_columns = (*FLOAT_COLUMNS, "ad_sales") if "ad_sales" in work else FLOAT_COLUMNS
    for column in money_columns:
        raw_values = work[column]
        converted = pd.Series(
            pd.to_numeric(raw_values, errors="coerce"),
            index=work.index,
            dtype="Float64",
        )
        finite_mask = converted.map(
            lambda value: False if pd.isna(value) else isfinite(float(value))
        )
        bool_mask = raw_values.map(pd.api.types.is_bool)
        valid_mask = converted.notna() & finite_mask & ~bool_mask

        if column == "ad_sales":
            usable = valid_mask & converted.ge(0)
            for position in work.index[~usable]:
                add_issue("Warning", "INCOMPLETE_AD_SALES", int(position), column,
                          "广告归因销售额缺失或无效，所属分组的广告 ROAS 留空。")
            work[column] = converted.where(usable)
            continue

        invalid_mask = ~missing_masks[column] & ~valid_mask
        for position in work.index[invalid_mask]:
            add_issue(
                "Error",
                "INVALID_NUMERIC_VALUE",
                int(position),
                column,
                f"字段 {column} 必须是可转换的数值：{raw_values.at[position]!r}。",
            )

        converted = converted.where(valid_mask)
        work[column] = converted.astype("Float64")

    for column in FLOAT_COLUMNS:
        negative_mask = work[column].notna() & work[column].lt(0)
        for position in work.index[negative_mask]:
            add_issue(
                "Error",
                "NEGATIVE_VALUE",
                int(position),
                column,
                f"字段 {column} 不允许为负数：{work.at[position, column]}。",
            )

    valid_click_relation = (
        work["clicks"].notna()
        & work["impressions"].notna()
        & work["clicks"].ge(0)
        & work["impressions"].ge(0)
    )
    clicks_error_mask = valid_click_relation & work["clicks"].gt(work["impressions"])
    for position in work.index[clicks_error_mask]:
        add_issue(
            "Error",
            "CLICKS_GT_IMPRESSIONS",
            int(position),
            "clicks",
            "clicks 不能大于 impressions。",
        )

    duplicate_positions: set[int] = set()
    if total_rows:
        duplicate_positions = _exact_duplicate_positions(
            raw_work.loc[:, list(dataframe.columns)]
        )
        for position in sorted(duplicate_positions):
            add_issue(
                "Warning",
                "EXACT_DUPLICATE",
                position,
                None,
                "该行与之前的记录完全重复，已去重并仅保留首次出现的记录。",
            )

    valid_key_positions = [
        int(position)
        for position in work.index
        if position not in invalid_key_positions
    ]
    key_by_position = list(work[list(BUSINESS_KEY_COLUMNS)].itertuples(index=False, name=None))
    representatives_by_key: dict[tuple[Any, ...], list[int]] = {}
    for position in valid_key_positions:
        if position in duplicate_positions:
            continue
        representatives_by_key.setdefault(key_by_position[position], []).append(position)

    candidates = [
        i for positions in representatives_by_key.values() if len(positions) > 1
        for i in positions if i not in error_positions
    ]
    normalized_duplicates = _normalized_duplicates(raw_work, work, candidates)
    duplicate_positions.update(normalized_duplicates)
    for position in sorted(normalized_duplicates):
        add_issue("Warning", "NORMALIZED_DUPLICATE", position, None,
                  "业务字段规范化后相同，仅保留首条。请核查格式或导出批次。")
    conflict_keys = {
        key for key, positions in representatives_by_key.items()
        if len(positions) > 1 and sum(i not in duplicate_positions for i in positions) > 1
    }
    for position in valid_key_positions:
        if position in duplicate_positions:
            continue
        if key_by_position[position] in conflict_keys:
            add_issue(
                "Error",
                "BUSINESS_KEY_CONFLICT",
                int(position),
                None,
                "相同业务键存在内容不一致的多条记录，冲突记录已全部排除。",
            )

    clean_positions = [
        int(position)
        for position in work.index
        if position not in error_positions and position not in duplicate_positions
    ]
    retained = work.loc[clean_positions]
    if clean_positions:
        checks = (
            (retained["orders"].eq(0) & retained["sales"].gt(0),
             "SALES_WITHOUT_ORDERS", "sales", "有销售额但订单为零，请核查补录或结算日期。"),
            (retained["units_sold"].eq(0) & retained["sales"].gt(0),
             "SALES_WITHOUT_UNITS", "sales", "有销售额但销量为零，请核查金额和销量。"),
            (retained["orders"].gt(0) & retained["units_sold"].eq(0),
             "ORDERS_WITHOUT_UNITS", "units_sold", "有订单但销量为零，请核查订单状态。"),
            (retained["ad_spend"].gt(0) & retained["impressions"].eq(0) & retained["clicks"].eq(0),
             "SPEND_WITHOUT_TRAFFIC", "ad_spend", "有广告花费但曝光和点击均为零，请核查数据来源。"),
            (retained["orders"].gt(retained["clicks"]),
             "ORDERS_GT_CLICKS", "orders", "orders 大于 clicks；订单可能包含自然订单，该行仍保留。"),
            (retained["refunds"].gt(retained["orders"]),
             "REFUNDS_GT_ORDERS", "refunds", "refunds 大于当天 orders；退款可能来自历史订单，该行仍保留。"),
        )
        for mask, code, field_name, message in checks:
            for position in retained.index[mask]:
                add_issue("Warning", code, int(position), field_name, message)

        # Compare names only within a site, where localization should be consistent.
        entity = list(INVENTORY_ENTITY_KEY)
        name_counts = retained.groupby(entity, sort=False)["product_name"].transform("nunique")
        for position in retained.index[name_counts.gt(1)]:
            add_issue("Warning", "INCONSISTENT_PRODUCT_NAME", int(position), "product_name",
                      "同一站点的 SKU 对应多个商品名称，请核查商品映射。")

        # Only a rejected row with a usable business key can supersede a snapshot.
        rejected = error_positions - invalid_key_positions
        if rejected:
            latest_rejected = {}
            for position in rejected:
                day, *site = key_by_position[position]
                key = tuple(site)
                latest_rejected[key] = max(day, latest_rejected.get(key, day))
            latest = retained.sort_values("date").drop_duplicates(entity, keep="last")
            for position in latest.index:
                last, *site = key_by_position[position]
                if last < latest_rejected.get(tuple(site), last):
                    add_issue("Warning", "STALE_INVENTORY", int(position), "inventory",
                              f"该站点 SKU 有更新记录被排除，库存沿用 {last} 的有效快照。")

    clean_data = retained.reset_index(drop=True)
    report.valid_rows = len(clean_data)
    report.excluded_rows = total_rows - report.valid_rows
    report.warning_rows = len(warning_positions)
    report.errors = errors
    return ValidationResult(clean_data=clean_data, report=report)
