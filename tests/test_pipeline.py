from __future__ import annotations

import csv
from collections import Counter
from dataclasses import fields
from io import BytesIO, StringIO
from pathlib import Path

import pandas as pd
import pytest

import src.pipeline as pipeline_module
from src.config import (
    CLICKS_WITHOUT_ORDERS,
    HIGH_IMPRESSIONS_LOW_CTR,
    HIGH_REFUND_RATE,
    LOW_AD_ROAS,
    LOW_CVR,
    LOW_ROAS,
    OUT_OF_STOCK,
    REQUIRED_COLUMNS,
    SPEND_WITHOUT_ORDERS,
    Thresholds,
)
from src.insights import build_insight_context
from src.diagnostics import DIAGNOSTIC_ISSUE_COLUMNS, DiagnosticsError
from src.loader import DataLoadError
from src.metrics import (
    BASE_MEASURES,
    DERIVED_METRICS,
    RATIO_METRICS,
    MetricsCalculationError,
)
from src.pipeline import (
    INVALID_STAGE_RESULT,
    PipelineError,
    PipelineResult,
    PipelineStatus,
    run_pipeline,
)
from src.validator import (
    ValidationReport,
    ValidationResult,
)


SAMPLE_PATH = (
    Path(__file__).parents[1] / "data" / "sample_ecommerce_data.csv"
)


class NamedBytesIO(BytesIO):
    def __init__(self, content: bytes, name: str) -> None:
        super().__init__(content)
        self.name = name


class ReadOnceStream:
    name = "upload.csv"

    def __init__(self, content: bytes) -> None:
        self._content = content
        self._consumed = False

    def read(self) -> bytes:
        if self._consumed:
            return b""
        self._consumed = True
        return self._content


class BrokenSeekStream:
    name = "upload.csv"

    def read(self) -> bytes:
        return b"unreachable"

    def seek(self, position: int) -> None:
        raise OSError("stream is not seekable")


def make_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "date": "2026-08-24",
        "marketplace": "Amazon",
        "country": "US",
        "sku": "SKU-A",
        "product_name": "Example Product",
        "impressions": 2000,
        "clicks": 100,
        "orders": 10,
        "units_sold": 10,
        "sales": 200.0,
        "ad_spend": 50.0,
        "refunds": 0,
        "inventory": 20,
    }
    row.update(overrides)
    return row


def csv_content(
    *rows: dict[str, object],
    columns: tuple[str, ...] = REQUIRED_COLUMNS,
) -> bytes:
    text = StringIO(newline="")
    writer = csv.DictWriter(text, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return text.getvalue().encode("utf-8")


def file_with_headers(frame: pd.DataFrame, extension: str) -> bytes:
    if extension == "csv":
        return frame.to_csv(index=False).encode("utf-8-sig")
    buffer = BytesIO()
    frame.to_excel(buffer, index=False, engine="openpyxl")
    return buffer.getvalue()


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
@pytest.mark.parametrize("second_header", ["sales", " Sales ", "SALES"])
def test_ambiguous_headers_stop_analysis_before_pandas_can_hide_duplicates(
    extension: str, second_header: str,
) -> None:
    data = pd.DataFrame([make_row()])
    data.insert(len(data.columns), second_header, [999], allow_duplicates=True)
    result = run_pipeline(file_with_headers(data, extension), filename=f"ops.{extension}")
    assert result.status is PipelineStatus.VALIDATION_FAILED
    assert result.metrics is result.diagnostics is None
    report = result.validation.report
    assert report.excluded_rows == 1
    assert [(i.code, i.field, i.row) for i in report.issues] == [("DUPLICATE_COLUMN", "sales", 1)]


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
def test_unambiguous_header_correction_is_reported_without_counting_a_data_row(
    extension: str,
) -> None:
    data = pd.DataFrame([make_row(sku="00123")]).rename(columns={"sales": " Sales ", "sku": "SKU"})
    result = run_pipeline(file_with_headers(data, extension), filename=f"ops.{extension}", group_by="sku")
    assert result.status is PipelineStatus.SUCCESS
    assert result.metrics.loc[0, "gmv"] == 200
    assert result.metrics.loc[0, "sku"] == "00123"
    report = result.validation.report
    assert report.warning_rows == 0
    assert [(i.code, i.field, i.row) for i in report.issues] == [
        ("NORMALIZED_COLUMN", "sku", 1), ("NORMALIZED_COLUMN", "sales", 1)
    ]


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
@pytest.mark.parametrize(("codes", "fatal"), [
    ([" usd ", "USD"], None),
    (["USD", "EUR"], "MIXED_CURRENCY"),
    (["cny", "CNY"], "UNSUPPORTED_CURRENCY"),
    (["USD", ""], "MISSING_CURRENCY"),
])
def test_currency_is_checked_before_excluding_invalid_rows(extension, codes, fatal):
    frame = pd.DataFrame([make_row(), make_row(sku="B", sales=-1)])
    frame[" Currency "] = codes
    result = run_pipeline(file_with_headers(frame, extension), filename=f"upload.{extension}")
    if fatal:
        assert result.status is PipelineStatus.VALIDATION_FAILED
        assert [e.code for e in result.validation.report.fatal_errors] == [fatal]
        assert result.validation.report.excluded_rows == 2
        assert result.metrics is None and result.diagnostics is None
    else:
        assert result.status is PipelineStatus.SUCCESS
        assert result.validation.clean_data["currency"].tolist() == ["USD"]
        assert result.metrics.loc[0, "sales"] == 200


@pytest.mark.parametrize("sales", [33.97, 33.98, 33.99])
def test_decimal_totals_do_not_trigger_a_false_alert_at_break_even(sales):
    result = run_pipeline(csv_content(
        make_row(sales=sales, ad_spend=19.51),
        make_row(date="2026-08-25", sales=0, ad_spend=14.47),
    ), filename="amounts.csv")
    row = result.metrics.iloc[0]
    assert row["ad_spend"] == 33.98
    assert row["roas"] == sales / 33.98
    assert result.diagnostics["code"].tolist() == ([LOW_ROAS] if sales < 33.98 else [])
    assert "ad_roas" not in result.metrics


@pytest.mark.parametrize("invalid", ["", "bad", -1, "inf"])
def test_attribution_is_all_or_nothing_per_group_and_zero_is_valid(invalid):
    result = run_pipeline(csv_content(
        make_row(sku="A", ad_sales=0),
        make_row(sku="B", sales=20, ad_sales=10),
        make_row(sku="B", date="2026-08-25", sales=20, ad_sales=invalid),
        make_row(sku="C", ad_sales=20, ad_spend=0),
        columns=(*REQUIRED_COLUMNS, "ad_sales"),
    ), filename="ads.csv", group_by="sku")
    assert result.validation.report.valid_rows == 4
    assert [w.code for w in result.validation.report.warnings] == ["INCOMPLETE_AD_SALES"]
    metrics = result.metrics.set_index("sku")
    assert metrics.at["A", "roas"] == 4 and metrics.at["A", "ad_roas"] == 0
    assert pd.isna(metrics.at["B", "ad_sales"]) and pd.isna(metrics.at["B", "ad_roas"])
    assert metrics.at["B", "roas"] == 0.4
    assert pd.isna(metrics.at["C", "ad_roas"])
    assert result.diagnostics[["sku", "code"]].values.tolist() == [
        ["A", LOW_AD_ROAS], ["B", LOW_ROAS],
    ]


@pytest.mark.parametrize("group", [None, "sku", "marketplace", ["marketplace", "country", "sku"]])
def test_local_stockout_survives_aggregation_and_uses_latest_valid_snapshot(group):
    result = run_pipeline(csv_content(
        make_row(inventory=35),
        make_row(country="DE", date="2026-08-26", inventory=20, sales=-1),
        make_row(country="DE", date="2026-08-25", inventory=0, units_sold=0, orders=0, sales=0),
        make_row(country="DE", inventory=50),
        make_row(country="FR", inventory=0, units_sold=0, orders=0, sales=0),
    ), filename="sites.csv", group_by=group)
    assert result.metrics["inventory"].sum() == 35
    if len(result.metrics) == 1:
        assert result.metrics.loc[0, "inventory_as_of"] == "2026-08-24 – 2026-08-25"
    else:
        assert result.metrics.set_index("country").at["DE", "inventory_as_of"] == "2026-08-25"
    signals = result.diagnostics.loc[result.diagnostics["code"] == OUT_OF_STOCK]
    assert signals["actual_value"].tolist() == [0]
    assert signals.iloc[0]["evidence"] == {
        "marketplace": "Amazon", "country": "DE", "sku": "SKU-A",
        "snapshot_date": "2026-08-25", "units_sold": 10, "minimum_units_sold": 1,
    }
    assert [(w.code, w.row) for w in result.validation.report.warnings] == [("STALE_INVENTORY", 4)]


def test_replenished_stock_only_triggers_on_the_affected_day():
    content = csv_content(
        make_row(inventory=0), make_row(country="DE", inventory=0),
        make_row(date="2026-08-25", inventory=5),
        make_row(date="2026-08-25", country="DE", inventory=7),
    )
    overall = run_pipeline(content, filename="stock.csv")
    assert overall.diagnostics.empty
    daily = run_pipeline(content, filename="stock.csv", group_by="date")
    assert daily.diagnostics["code"].tolist() == [OUT_OF_STOCK, OUT_OF_STOCK]
    assert [item["country"] for item in daily.diagnostics["evidence"]] == ["DE", "US"]
    assert daily.diagnostics["date"].astype(str).tolist() == ["2026-08-24"] * 2


def test_business_relationship_warnings_preserve_rows_and_respect_localized_names():
    result = run_pipeline(csv_content(
        make_row(country=" us ", units_sold=0, orders=0, impressions=0, clicks=0),
        make_row(date="2026-08-25", product_name="Renamed", units_sold=0),
        make_row(country="DE", product_name="Lokaler Name"),
    ), filename="review.csv", group_by="country")
    assert result.validation.report.valid_rows == 3
    assert result.metrics.set_index("country").at["US", "sales"] == 400
    assert {(w.code, w.row) for w in result.validation.report.warnings} == {
        ("NORMALIZED_COUNTRY", 2), ("INCONSISTENT_PRODUCT_NAME", 2),
        ("INCONSISTENT_PRODUCT_NAME", 3), ("SALES_WITHOUT_ORDERS", 2),
        ("SALES_WITHOUT_UNITS", 2), ("SALES_WITHOUT_UNITS", 3),
        ("ORDERS_WITHOUT_UNITS", 3), ("SPEND_WITHOUT_TRAFFIC", 2),
    }


@pytest.mark.parametrize("extra", [None, {"warehouse": "W2"}, {"sales": "200.000000000000001"}])
def test_normalized_duplicates_ignore_export_metadata_but_keep_business_conflicts(extra):
    first = make_row(warehouse="W1", export_batch="one", sales="200.00")
    second = dict(first, export_batch="two", sales="200", clicks="100.0", sku=" SKU-A ")
    rows = [first, second]
    if extra:
        rows.append(dict(first, **extra))
    result = run_pipeline(csv_content(*rows, columns=tuple(first)), filename="batches.csv")
    assert [w.code for w in result.validation.report.warnings] == ["NORMALIZED_DUPLICATE"]
    if extra:
        assert result.status is PipelineStatus.NO_VALID_ROWS
        assert result.validation.report.excluded_rows == 3
        assert [e.code for e in result.validation.report.errors] == ["BUSINESS_KEY_CONFLICT"] * 2
    else:
        assert result.metrics.loc[0, "sales"] == 200
        assert result.validation.clean_data["export_batch"].tolist() == ["one"]


def test_overview_separates_independent_issues_and_merges_related_conversion_signals():
    content = csv_content(
        make_row(sku="Y", sales=100, ad_spend=200, inventory=0, refunds=3),
        make_row(sku="Y", country="DE", sales=100, ad_spend=200, inventory=0, refunds=3),
        make_row(sku="X", orders=0, units_sold=0, sales=0, ad_spend=700),
        make_row(sku="Z", sales=100, ad_spend=800),
    )
    result = run_pipeline(content, filename="ops.csv", group_by="sku")
    overview = result.overview
    assert overview.period["affected_skus"] == 3
    assert overview.period["sku_signals"] == len(result.diagnostics) == 9
    tasks = overview.priorities
    assert [t["priority"] for t in tasks] == ["高"] * 4 + ["中"] * 2
    assert tasks[0]["sku"] == "X" and len(tasks[0]["codes"]) == 4
    assert tasks[0]["issue"] == "广告消耗无订单"
    assert tasks[4]["sku"] == "Z"
    assert len([t for t in tasks if t["sku"] == "Y"]) == 4
    sites = [t["fact"] for t in tasks if t["codes"] == (OUT_OF_STOCK,)]
    assert "DE / Y" in sites[0] and "US / Y" in sites[1]
    assert Counter(code for t in tasks for code in t["codes"]) == Counter(result.diagnostics["code"])
    overall = run_pipeline(content, filename="ops.csv")
    assert overall.overview.priorities == tasks
    assert overall.overview.period == overview.period


def test_overview_weekly_windows_are_complete_and_ratios_use_period_totals():
    rows = [make_row(
        date=f"2026-08-{i:02d}", sales=10 if i <= 7 else 15,
        ad_spend=0 if i <= 7 else 5, orders=10 if i <= 7 else 15,
        refunds=0 if i <= 7 else 3,
    ) for i in range(1, 15)]
    overview = run_pipeline(csv_content(*rows), filename="weeks.csv", group_by="sku").overview
    weekly = overview.weekly
    assert weekly["previous"] == "2026-08-01 – 2026-08-07"
    assert weekly["current"] == "2026-08-08 – 2026-08-14"
    assert weekly["sales"] == (70, 105, 0.5)
    assert weekly["ad_spend"] == (0, 35, None)
    assert pd.isna(weekly["roas"][0]) and weekly["roas"][2] is None
    assert weekly["cvr"][2] == pytest.approx(5)
    assert weekly["refund_rate"][2] == pytest.approx(20)
    # A new SKU on just one day leaves file-level day coverage at 100%.
    missing = run_pipeline(csv_content(*rows, make_row(sku="B", date="2026-08-07")), filename="gaps.csv")
    assert missing.overview.period["day_coverage"] == 1
    assert "缺少" in missing.overview.weekly["reason"]
    rows[4]["sales"] = -1
    rejected = run_pipeline(csv_content(*rows), filename="bad.csv")
    assert rejected.overview.period["day_coverage"] == 13 / 14
    assert rejected.overview.period["valid_row_rate"] == 13 / 14
    assert "reason" in rejected.overview.weekly


def test_thresholds_reach_selected_grain_sku_rollup_and_ai_without_leaking_across_runs():
    data = csv_content(make_row(ad_sales=75), columns=(*REQUIRED_COLUMNS, "ad_sales"))
    limits = Thresholds(ctr=.06, cvr=.11, roas=8, ad_roas=2, refund_rate=.25)
    result = run_pipeline(data, filename="limits.csv", group_by="country", thresholds=limits)
    assert dict(zip(result.diagnostics["code"], result.diagnostics["threshold"])) == {
        HIGH_IMPRESSIONS_LOW_CTR: .06, LOW_CVR: .11, LOW_AD_ROAS: 2,
    }
    assert result.overview.period["affected_skus"] == 1 and result.overview.period["sku_signals"] == 3
    context = build_insight_context(result)
    assert context.analysis_scope["thresholds"]["ad_roas"] == 2
    assert "阈值 11.00%" in str(result.overview.priorities)
    assert run_pipeline(data, filename="limits.csv").diagnostics.empty


@pytest.mark.parametrize("bad", [{"ctr": 1.01}, {"roas": -1}, {"ad_roas": float("nan")},
                                {"cvr": float("inf")}, {"refund_rate": True}])
def test_reject_invalid_thresholds(bad):
    with pytest.raises(ValueError):
        Thresholds(**bad)


def test_custom_limits_are_strict_and_do_not_remove_minimum_sample_checks():
    limits = Thresholds(ctr=.05, cvr=.10, roas=4, refund_rate=.20)
    data = csv_content(make_row(refunds=2), make_row(sku="tiny", impressions=50, clicks=1, orders=1, refunds=1))
    result = run_pipeline(data, filename="equal.csv", thresholds=limits, group_by="sku")
    assert result.diagnostics.empty


def test_execution_order_and_stage_results_are_passed_by_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    source = object()
    requested_group_by = ["marketplace", "country", "sku"]
    raw = pd.DataFrame({"raw": [1]})
    clean = pd.DataFrame({"clean": [1]})
    metrics = pd.DataFrame({"metrics": [1]})
    diagnostics = pd.DataFrame({"diagnostics": [1]})
    validation = ValidationResult(
        clean_data=clean,
        report=ValidationReport(total_rows=1, valid_rows=1),
    )

    def fake_load_file(
        received_source: object,
        filename: str | None = None,
        *, sheet_name: str | None = None,
    ) -> pd.DataFrame:
        events.append("load")
        assert received_source is source
        assert filename == "upload.csv"
        assert sheet_name is None
        return raw

    def fake_validate(dataframe: pd.DataFrame) -> ValidationResult:
        events.append("validate")
        assert dataframe is raw
        return validation

    def fake_metrics(
        dataframe: pd.DataFrame,
        group_by: object = None,
    ) -> pd.DataFrame:
        events.append("metrics")
        assert dataframe is clean
        assert group_by is requested_group_by
        return metrics

    def fake_diagnostics(dataframe: pd.DataFrame, *, clean_data: pd.DataFrame, thresholds) -> pd.DataFrame:
        events.append("diagnostics")
        assert dataframe is metrics
        assert clean_data is clean
        return diagnostics

    monkeypatch.setattr(pipeline_module, "load_file", fake_load_file)
    monkeypatch.setattr(pipeline_module, "validate_dataframe", fake_validate)
    monkeypatch.setattr(pipeline_module, "calculate_metrics", fake_metrics)
    monkeypatch.setattr(pipeline_module, "diagnose_metrics", fake_diagnostics)
    def fake_overview(validated, groups, signals, thresholds):
        events.append("overview")
        assert validated is validation and groups is metrics and signals is diagnostics
        return object()

    monkeypatch.setattr(pipeline_module, "build_overview", fake_overview)

    result = run_pipeline(
        source,  # type: ignore[arg-type]
        filename="upload.csv",
        group_by=requested_group_by,
    )

    assert events == ["load", "validate", "metrics", "diagnostics", "overview"]
    assert result.status is PipelineStatus.SUCCESS
    assert result.validation is validation
    assert result.metrics is metrics
    assert result.diagnostics is diagnostics


def test_invalid_validation_result_raises_pipeline_error_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    downstream_calls: list[str] = []

    def must_not_calculate(*args: object, **kwargs: object) -> None:
        downstream_calls.append("metrics")

    def must_not_diagnose(*args: object, **kwargs: object) -> None:
        downstream_calls.append("diagnostics")

    monkeypatch.setattr(pipeline_module, "validate_dataframe", lambda _: None)
    monkeypatch.setattr(
        pipeline_module,
        "calculate_metrics",
        must_not_calculate,
    )
    monkeypatch.setattr(
        pipeline_module,
        "diagnose_metrics",
        must_not_diagnose,
    )

    with pytest.raises(PipelineError) as exc_info:
        run_pipeline(csv_content(make_row()), filename="input.csv")

    assert exc_info.value.code == INVALID_STAGE_RESULT
    assert exc_info.value.stage == "validation"
    assert "validate_dataframe" in exc_info.value.message
    assert "ValidationResult" in exc_info.value.message
    assert downstream_calls == []


def test_invalid_metrics_result_raises_pipeline_error_and_stops_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    diagnostics_called = False

    def must_not_diagnose(*args: object, **kwargs: object) -> None:
        nonlocal diagnostics_called
        diagnostics_called = True

    monkeypatch.setattr(pipeline_module, "calculate_metrics", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        pipeline_module,
        "diagnose_metrics",
        must_not_diagnose,
    )

    with pytest.raises(PipelineError) as exc_info:
        run_pipeline(csv_content(make_row()), filename="input.csv")

    assert exc_info.value.code == INVALID_STAGE_RESULT
    assert exc_info.value.stage == "metrics"
    assert "calculate_metrics" in exc_info.value.message
    assert "DataFrame" in exc_info.value.message
    assert diagnostics_called is False


def test_invalid_diagnostics_result_raises_pipeline_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pipeline_module,
        "diagnose_metrics",
        lambda _dataframe, *, clean_data, thresholds: None,
    )

    with pytest.raises(PipelineError) as exc_info:
        run_pipeline(csv_content(make_row()), filename="input.csv")

    assert exc_info.value.code == INVALID_STAGE_RESULT
    assert exc_info.value.stage == "diagnostics"
    assert "diagnose_metrics" in exc_info.value.message
    assert "DataFrame" in exc_info.value.message


def test_validation_fatal_short_circuits_metrics_and_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    columns = tuple(column for column in REQUIRED_COLUMNS if column != "sku")
    content = csv_content(make_row(), columns=columns)

    def must_not_run(*args: object, **kwargs: object) -> None:
        pytest.fail("Fatal Validation 后不得执行下游阶段。")

    monkeypatch.setattr(pipeline_module, "calculate_metrics", must_not_run)
    monkeypatch.setattr(pipeline_module, "diagnose_metrics", must_not_run)

    result = run_pipeline(content, filename="missing-sku.csv", group_by="sku")

    assert result.status is PipelineStatus.VALIDATION_FAILED
    assert result.validation.report.total_rows == 1
    assert result.validation.report.valid_rows == 0
    assert result.validation.report.excluded_rows == 1
    assert [issue.code for issue in result.validation.report.fatal_errors] == [
        "MISSING_REQUIRED_COLUMN"
    ]
    assert result.metrics is None
    assert result.diagnostics is None


def test_metrics_failure_propagates_and_short_circuits_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = MetricsCalculationError("TEST_METRICS_FAILURE", "metrics failed")

    def fail_metrics(*args: object, **kwargs: object) -> None:
        raise failure

    def must_not_diagnose(*args: object, **kwargs: object) -> None:
        pytest.fail("Metrics 失败后不得执行 Diagnostics。")

    monkeypatch.setattr(pipeline_module, "calculate_metrics", fail_metrics)
    monkeypatch.setattr(pipeline_module, "diagnose_metrics", must_not_diagnose)

    with pytest.raises(MetricsCalculationError) as exc_info:
        run_pipeline(csv_content(make_row()), filename="input.csv")

    assert exc_info.value is failure


def test_diagnostics_failure_propagates_without_partial_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = DiagnosticsError("TEST_DIAGNOSTICS_FAILURE", "diagnostics failed")

    def fail_diagnostics(dataframe: pd.DataFrame, *, clean_data: pd.DataFrame, thresholds) -> None:
        raise failure

    monkeypatch.setattr(pipeline_module, "diagnose_metrics", fail_diagnostics)

    with pytest.raises(DiagnosticsError) as exc_info:
        run_pipeline(csv_content(make_row()), filename="input.csv")

    assert exc_info.value is failure


@pytest.mark.parametrize(
    ("source", "filename", "expected_code"),
    [
        (b"data", "input.txt", "UNSUPPORTED_FILE_TYPE"),
        (b"", "input.csv", "EMPTY_FILE"),
        (b"first,second\n1\n", "input.csv", "MALFORMED_CSV"),
        (b"not an xlsx workbook", "input.xlsx", "FILE_READ_ERROR"),
    ],
    ids=["unsupported", "empty", "malformed-csv", "corrupt-xlsx"],
)
def test_loader_failures_propagate_unchanged(
    source: bytes,
    filename: str,
    expected_code: str,
) -> None:
    with pytest.raises(DataLoadError) as exc_info:
        run_pipeline(source, filename=filename)

    assert exc_info.value.code == expected_code


def test_explicit_filename_overrides_path_suffix() -> None:
    with pytest.raises(DataLoadError) as exc_info:
        run_pipeline(SAMPLE_PATH, filename="override.xlsx")

    assert exc_info.value.code == "FILE_READ_ERROR"


def test_explicit_filename_overrides_file_like_name() -> None:
    source = NamedBytesIO(csv_content(make_row()), "actual.csv")

    with pytest.raises(DataLoadError) as exc_info:
        run_pipeline(source, filename="override.xlsx")

    assert exc_info.value.code == "FILE_READ_ERROR"


def test_file_like_name_is_used_when_explicit_filename_is_absent() -> None:
    source = NamedBytesIO(csv_content(make_row()), "actual.csv")

    result = run_pipeline(source, group_by="sku")

    assert result.status is PipelineStatus.SUCCESS
    assert result.metrics is not None
    assert result.metrics["sku"].tolist() == ["SKU-A"]


def test_bytes_without_filename_do_not_trigger_format_sniffing() -> None:
    with pytest.raises(DataLoadError) as exc_info:
        run_pipeline(csv_content(make_row()))

    assert exc_info.value.code == "UNSUPPORTED_FILE_TYPE"


def test_csv_bytes_with_xlsx_filename_are_not_sniffed_as_csv() -> None:
    with pytest.raises(DataLoadError) as exc_info:
        run_pipeline(csv_content(make_row()), filename="upload.xlsx")

    assert exc_info.value.code == "FILE_READ_ERROR"


def test_validation_error_excludes_bad_row_and_continues_pipeline() -> None:
    valid = make_row(
        sku="SKU-LOW-CTR",
        impressions=1000,
        clicks=5,
        orders=1,
        units_sold=1,
        sales=20.0,
        ad_spend=5.0,
    )
    invalid = make_row(
        date="2026-08-25",
        sku="SKU-CLICK-ERROR",
        impressions=10,
        clicks=11,
    )

    result = run_pipeline(
        csv_content(valid, invalid),
        filename="mixed.csv",
        group_by="sku",
    )

    assert result.status is PipelineStatus.SUCCESS
    assert result.validation.report.valid_rows == 1
    assert result.validation.report.excluded_rows == 1
    assert [issue.code for issue in result.validation.report.errors] == [
        "CLICKS_GT_IMPRESSIONS"
    ]
    assert result.metrics is not None
    assert result.metrics["sku"].tolist() == ["SKU-LOW-CTR"]
    assert result.diagnostics is not None
    assert result.diagnostics["code"].tolist() == [
        HIGH_IMPRESSIONS_LOW_CTR
    ]


def test_validation_warnings_are_retained_and_continue_pipeline() -> None:
    warning_row = make_row(
        sku="SKU-WARNING",
        impressions=100,
        clicks=10,
        orders=15,
        units_sold=15,
        sales=300.0,
        ad_spend=50.0,
        refunds=20,
    )

    result = run_pipeline(
        csv_content(warning_row),
        filename="warnings.csv",
        group_by="sku",
    )

    assert result.status is PipelineStatus.SUCCESS
    assert result.validation.report.valid_rows == 1
    assert result.validation.report.excluded_rows == 0
    assert {issue.code for issue in result.validation.report.warnings} == {
        "ORDERS_GT_CLICKS",
        "REFUNDS_GT_ORDERS",
    }
    assert result.metrics is not None
    assert result.metrics.loc[0, "cvr"] == 1.5
    assert result.metrics.loc[0, "refund_rate"] == pytest.approx(20 / 15)
    assert result.diagnostics is not None
    assert result.diagnostics["code"].tolist() == [HIGH_REFUND_RATE]


def test_all_rows_excluded_without_fatal_returns_no_valid_rows_with_typed_tables() -> None:
    invalid = make_row(impressions=10, clicks=11)

    result = run_pipeline(
        csv_content(invalid),
        filename="all-invalid.csv",
        group_by="sku",
    )

    assert result.status is PipelineStatus.NO_VALID_ROWS
    assert not result.validation.report.has_fatal_errors
    assert result.validation.report.valid_rows == 0
    assert result.validation.report.excluded_rows == 1
    assert result.metrics is not None
    assert result.metrics.empty
    assert list(result.metrics.columns) == [
        "sku",
        *BASE_MEASURES,
        *DERIVED_METRICS,
        "inventory_as_of",
    ]
    assert result.metrics["sku"].dtype == result.validation.clean_data["sku"].dtype
    assert all(
        str(result.metrics[column].dtype) == "Int64"
        for column in (
            "impressions",
            "clicks",
            "orders",
            "units_sold",
            "refunds",
            "inventory",
        )
    )
    assert all(
        str(result.metrics[column].dtype) == "Float64"
        for column in ("sales", "ad_spend", "gmv")
    )
    assert all(
        str(result.metrics[column].dtype) == "float64"
        for column in RATIO_METRICS
    )
    assert isinstance(result.metrics.index, pd.RangeIndex)
    assert result.diagnostics is not None
    assert result.diagnostics.empty
    assert result.diagnostics.columns.tolist() == [
        "sku",
        *DIAGNOSTIC_ISSUE_COLUMNS,
    ]
    assert result.diagnostics["sku"].dtype == result.metrics["sku"].dtype
    assert all(
        str(result.diagnostics[column].dtype) == "object"
        for column in ("code", "severity", "metric", "evidence", "message")
    )
    assert all(
        str(result.diagnostics[column].dtype) == "Float64"
        for column in ("actual_value", "threshold")
    )
    assert isinstance(result.diagnostics.index, pd.RangeIndex)


@pytest.mark.parametrize(
    ("group_by", "dimensions", "expected_rows"),
    [
        (None, [], 1),
        ([], [], 1),
        ((), [], 1),
        ("sku", ["sku"], 12),
        ("marketplace", ["marketplace"], 2),
        ("country", ["country"], 2),
        (["marketplace", "country"], ["marketplace", "country"], 3),
        (("marketplace", "country"), ["marketplace", "country"], 3),
        (("country", "marketplace"), ["country", "marketplace"], 3),
        (
            ["marketplace", "country", "sku"],
            ["marketplace", "country", "sku"],
            12,
        ),
        (
            ["date", "marketplace", "country", "sku"],
            ["date", "marketplace", "country", "sku"],
            14,
        ),
    ],
    ids=[
        "overall-none",
        "overall-list",
        "overall-tuple",
        "sku",
        "marketplace",
        "country",
        "marketplace-country-list",
        "marketplace-country-tuple",
        "tuple-order-preserved",
        "marketplace-country-sku",
        "full-business-key",
    ],
)
def test_group_by_is_forwarded_to_real_metrics(
    group_by: object,
    dimensions: list[str],
    expected_rows: int,
) -> None:
    result = run_pipeline(SAMPLE_PATH, group_by=group_by)  # type: ignore[arg-type]

    assert result.status is PipelineStatus.SUCCESS
    assert result.metrics is not None
    assert len(result.metrics) == expected_rows
    assert result.metrics.columns[: len(dimensions)].tolist() == dimensions
    assert result.diagnostics is not None
    assert result.diagnostics.columns[: len(dimensions)].tolist() == dimensions


def test_invalid_group_by_propagates_metrics_error() -> None:
    with pytest.raises(MetricsCalculationError) as exc_info:
        run_pipeline(SAMPLE_PATH, group_by=["sales"])

    assert exc_info.value.code == "INVALID_GROUP_BY"


def test_bytes_and_file_like_sources_use_loader_filename_contract() -> None:
    content = csv_content(make_row())
    byte_result = run_pipeline(content, filename="upload.csv", group_by="sku")
    file_object = BytesIO(content)
    before = file_object.getvalue()
    file_result = run_pipeline(
        file_object,
        filename="upload.csv",
        group_by="sku",
    )

    assert byte_result.status is PipelineStatus.SUCCESS
    assert file_result.status is PipelineStatus.SUCCESS
    assert file_object.getvalue() == before
    assert byte_result.metrics is not None
    assert file_result.metrics is not None
    pd.testing.assert_frame_equal(byte_result.metrics, file_result.metrics)


def test_seekable_file_like_is_rewound_for_reuse_and_left_at_end() -> None:
    content = csv_content(make_row())
    source = BytesIO(content)
    source.seek(7)

    first = run_pipeline(source, filename="upload.csv", group_by="sku")
    first_end_position = source.tell()
    second = run_pipeline(source, filename="upload.csv", group_by="sku")

    assert first.status is PipelineStatus.SUCCESS
    assert second.status is PipelineStatus.SUCCESS
    assert first_end_position == len(content)
    assert source.tell() == len(content)
    assert first.metrics is not None and second.metrics is not None
    pd.testing.assert_frame_equal(first.metrics, second.metrics)


def test_non_seekable_stream_is_consumed_and_not_reusable() -> None:
    source = ReadOnceStream(csv_content(make_row()))

    first = run_pipeline(source, group_by="sku")  # type: ignore[arg-type]

    assert first.status is PipelineStatus.SUCCESS
    with pytest.raises(DataLoadError) as exc_info:
        run_pipeline(source, group_by="sku")  # type: ignore[arg-type]
    assert exc_info.value.code == "EMPTY_FILE"


def test_broken_seek_is_loader_file_read_error() -> None:
    with pytest.raises(DataLoadError) as exc_info:
        run_pipeline(BrokenSeekStream(), group_by="sku")  # type: ignore[arg-type]

    assert exc_info.value.code == "FILE_READ_ERROR"
    assert isinstance(exc_info.value.__cause__, OSError)


def test_xlsx_source_runs_through_complete_pipeline() -> None:
    workbook = BytesIO()
    with pd.ExcelWriter(workbook, engine="openpyxl") as writer:
        pd.DataFrame([make_row()]).to_excel(writer, index=False)

    result = run_pipeline(
        workbook.getvalue(),
        filename="upload.xlsx",
        group_by="sku",
    )

    assert result.status is PipelineStatus.SUCCESS
    assert result.validation.report.valid_rows == 1
    assert result.metrics is not None
    assert result.metrics["sku"].tolist() == ["SKU-A"]
    assert result.diagnostics is not None


def test_pipeline_result_has_one_source_of_truth_for_stage_data() -> None:
    result = run_pipeline(SAMPLE_PATH, group_by="sku")

    assert [field.name for field in fields(PipelineResult)] == [
        "status",
        "validation",
        "metrics",
        "diagnostics",
        "overview",
        "source_sheet",
    ]
    assert not hasattr(result, "raw_data")
    assert not hasattr(result, "clean_data")
    assert result.validation.clean_data is not None


def test_pipeline_is_deterministic_for_same_source_and_group_by() -> None:
    first = run_pipeline(SAMPLE_PATH, group_by="sku")
    second = run_pipeline(SAMPLE_PATH, group_by="sku")

    assert first.status is second.status is PipelineStatus.SUCCESS
    assert first.validation.report.to_dict() == second.validation.report.to_dict()
    pd.testing.assert_frame_equal(
        first.validation.clean_data,
        second.validation.clean_data,
    )
    assert first.metrics is not None and second.metrics is not None
    assert first.diagnostics is not None and second.diagnostics is not None
    pd.testing.assert_frame_equal(first.metrics, second.metrics)
    pd.testing.assert_frame_equal(first.diagnostics, second.diagnostics)


def test_sample_end_to_end_uses_pipeline_entrypoint() -> None:
    result = run_pipeline(SAMPLE_PATH, group_by="sku")

    assert result.status is PipelineStatus.SUCCESS
    assert result.validation.report.total_rows == 23
    assert result.validation.report.valid_rows == 14
    assert result.validation.report.excluded_rows == 9
    assert len(result.validation.report.fatal_errors) == 0
    assert result.validation.report.warning_rows == 3

    assert result.metrics is not None
    assert len(result.metrics) == 12
    assert result.diagnostics is not None
    assert len(result.diagnostics) == 11
    assert Counter(result.diagnostics["code"].tolist()) == {
        HIGH_IMPRESSIONS_LOW_CTR: 1,
        LOW_CVR: 2,
        CLICKS_WITHOUT_ORDERS: 1,
        SPEND_WITHOUT_ORDERS: 1,
        LOW_ROAS: 3,
        HIGH_REFUND_RATE: 2,
        OUT_OF_STOCK: 1,
    }

    issue_codes_by_sku = {
        sku: group["code"].tolist()
        for sku, group in result.diagnostics.groupby("sku", sort=False)
    }
    assert issue_codes_by_sku["SKU-LOW-CTR"] == [
        HIGH_IMPRESSIONS_LOW_CTR
    ]
    assert issue_codes_by_sku["SKU-LOW-ROAS"] == [LOW_ROAS]
    assert issue_codes_by_sku["SKU-STOCKOUT"] == [OUT_OF_STOCK]
    assert issue_codes_by_sku["SKU-NO-ORDER"] == [
        LOW_CVR,
        CLICKS_WITHOUT_ORDERS,
        SPEND_WITHOUT_ORDERS,
        LOW_ROAS,
    ]
    assert "SKU-NORMAL-US" not in issue_codes_by_sku
    assert "SKU-ORDER-WARNING" not in issue_codes_by_sku
    assert "SKU-CLICK-ERROR" not in result.metrics["sku"].tolist()
    assert "SKU-KEY-CONFLICT" not in result.metrics["sku"].tolist()
