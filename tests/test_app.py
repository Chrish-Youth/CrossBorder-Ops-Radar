from __future__ import annotations

import csv
from copy import deepcopy
from io import BytesIO, StringIO
import importlib
import logging
import json
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook
import pytest
from streamlit.testing.v1 import AppTest
from streamlit.dataframe_util import (
    convert_arrow_bytes_to_pandas_df,
    convert_pandas_df_to_arrow_bytes,
)

import app
from src import ui_text as ui
import src.pipeline as pipeline_module
import src.report as report_module
from src.config import REQUIRED_COLUMNS
from src.diagnostics import DiagnosticsError
from src.loader import DataLoadError
from src.metrics import MetricsCalculationError
from src.pipeline import PipelineError, PipelineStatus, run_pipeline
from src.report import ReportError, VALIDATION_FAILED_MESSAGE


PROJECT_ROOT = Path(__file__).parents[1]
APP_PATH = PROJECT_ROOT / "app.py"
SAMPLE_PATH = PROJECT_ROOT / "data" / "sample_ecommerce_data.csv"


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
    writer.writerows(rows)
    return text.getvalue().encode("utf-8")


def xlsx_content(*rows: dict[str, object]) -> bytes:
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        pd.DataFrame(rows).to_excel(writer, index=False)
    return output.getvalue()


def app_test() -> AppTest:
    return AppTest.from_file(str(APP_PATH), default_timeout=20).run()


def upload_and_run(
    filename: str,
    content: bytes,
    *,
    mime_type: str = "text/csv",
    group_label: str = "SKU",
) -> AppTest:
    at = app_test()
    at.file_uploader("operations_data_upload").upload(filename, content, mime_type).run()
    at.selectbox("analysis_level").select(group_label).run()
    return at.button("run_analysis").click().run(timeout=20)


def prepare_excel(at: AppTest) -> None:
    if at.radio("report_language").value != "原始字段版":
        at.radio("report_language").set_value("原始字段版").run()
    assert at.session_state["excel_bytes"] is None
    assert not at.download_button
    at.button("prepare_excel_report").click().run(timeout=20)
    assert not at.exception


def workbook_from_session(at: AppTest):
    excel_bytes = at.session_state["excel_bytes"]
    assert excel_bytes is not None
    return load_workbook(BytesIO(excel_bytes))


def workbook_summary_values(workbook: object) -> dict[tuple[str, str], object]:
    worksheet = workbook["Summary"]  # type: ignore[index]
    return {
        (row[0].value, row[1].value): row[2].value
        for row in worksheet.iter_rows(min_row=2)
    }


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Overall", None),
        ("SKU", ["sku"]),
        ("Marketplace", ["marketplace"]),
        ("Country", ["country"]),
        ("Marketplace + Country", ["marketplace", "country"]),
        (
            "Marketplace + Country + SKU",
            ["marketplace", "country", "sku"],
        ),
        (
            "Date + Marketplace + Country + SKU",
            ["date", "marketplace", "country", "sku"],
        ),
    ],
)
def test_group_by_options_map_to_metrics_api(
    label: str,
    expected: list[str] | None,
) -> None:
    assert app.resolve_group_by(label) == expected


def test_group_by_resolution_returns_an_independent_list() -> None:
    first = app.resolve_group_by("SKU")
    assert first is not None
    first.append("country")

    assert app.resolve_group_by("SKU") == ["sku"]


def test_unknown_group_by_label_is_rejected() -> None:
    with pytest.raises(ValueError):
        app.resolve_group_by("By Revenue")


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("amazon.csv", "amazon_crossborder_ops_radar.xlsx"),
        ("amazon.data.csv", "amazon.data_crossborder_ops_radar.xlsx"),
        ("archive.tar.csv", "archive.tar_crossborder_ops_radar.xlsx"),
        ("../../amazon.csv", "amazon_crossborder_ops_radar.xlsx"),
        (r"..\..\amazon.xlsx", "amazon_crossborder_ops_radar.xlsx"),
        ("商品 数据.csv", "商品_数据_crossborder_ops_radar.xlsx"),
        (".", app.DEFAULT_DOWNLOAD_FILENAME),
        ("..", app.DEFAULT_DOWNLOAD_FILENAME),
        ("", app.DEFAULT_DOWNLOAD_FILENAME),
        (None, app.DEFAULT_DOWNLOAD_FILENAME),
    ],
)
def test_download_filename_is_deterministic_and_path_safe(
    filename: str | None,
    expected: str,
) -> None:
    first = app.build_download_filename(filename)
    second = app.build_download_filename(filename)

    assert first == second == expected
    assert len(first.encode("utf-8")) <= app.MAX_DOWNLOAD_FILENAME_BYTES


@pytest.mark.parametrize("extra_bytes", [0, 1, 5000])
def test_ascii_download_filename_respects_utf8_byte_boundary(
    extra_bytes: int,
) -> None:
    suffix_bytes = len(app.DOWNLOAD_FILENAME_SUFFIX.encode("utf-8"))
    stem_budget = app.MAX_DOWNLOAD_FILENAME_BYTES - suffix_bytes
    stem = "a" * (stem_budget + extra_bytes)

    filename = app.build_download_filename(f"{stem}.csv")

    assert filename == "a" * stem_budget + app.DOWNLOAD_FILENAME_SUFFIX
    assert len(filename.encode("utf-8")) == app.MAX_DOWNLOAD_FILENAME_BYTES


def test_unicode_download_filename_truncates_on_character_boundary() -> None:
    source_stem = "商品数据" * 1000

    filename = app.build_download_filename(f"{source_stem}.csv")
    encoded = filename.encode("utf-8")
    truncated_stem = filename.removesuffix(app.DOWNLOAD_FILENAME_SUFFIX)

    assert len(encoded) <= app.MAX_DOWNLOAD_FILENAME_BYTES
    assert encoded.decode("utf-8") == filename
    assert filename.endswith(app.DOWNLOAD_FILENAME_SUFFIX)
    assert source_stem.startswith(truncated_stem)
    assert "�" not in filename
    assert app.build_download_filename(f"{source_stem}.csv") == filename


def test_default_download_filename_respects_byte_limit() -> None:
    assert (
        len(app.DEFAULT_DOWNLOAD_FILENAME.encode("utf-8"))
        <= app.MAX_DOWNLOAD_FILENAME_BYTES
    )


def test_analysis_signature_is_stable_and_sensitive_to_content_and_grain() -> None:
    content = b"same-file-content"
    first = app.build_analysis_signature(content, "input.csv", ["sku"])
    second = app.build_analysis_signature(content, "input.csv", ["sku"])
    changed_content = app.build_analysis_signature(
        b"different-file-content",
        "input.csv",
        ["sku"],
    )
    changed_filename = app.build_analysis_signature(
        content,
        "renamed.csv",
        ["sku"],
    )
    changed_grain = app.build_analysis_signature(content, "input.csv", None)

    assert first == second
    assert first != changed_content
    assert first != changed_filename
    assert first != changed_grain


def test_analysis_signature_freezes_group_by_representation() -> None:
    content = b"signature-content"

    overall_none = app.build_analysis_signature(content, "input.csv", None)
    overall_list = app.build_analysis_signature(content, "input.csv", [])
    overall_tuple = app.build_analysis_signature(  # type: ignore[arg-type]
        content,
        "input.csv",
        (),
    )
    sku_list = app.build_analysis_signature(content, "input.csv", ["sku"])
    sku_tuple = app.build_analysis_signature(  # type: ignore[arg-type]
        content,
        "input.csv",
        ("sku",),
    )

    assert overall_none != overall_list
    assert overall_list == overall_tuple
    assert sku_list == sku_tuple


@pytest.mark.parametrize(
    ("error", "title", "code", "stage"),
    [
        (
            DataLoadError("EMPTY_FILE", "empty"),
            "File could not be loaded.",
            "EMPTY_FILE",
            None,
        ),
        (
            PipelineError("INVALID_STAGE_RESULT", "metrics", "invalid"),
            "Internal pipeline contract error.",
            "INVALID_STAGE_RESULT",
            "metrics",
        ),
        (
            MetricsCalculationError("INVALID_GROUP_BY", "invalid"),
            "Metrics calculation failed.",
            "INVALID_GROUP_BY",
            None,
        ),
        (
            DiagnosticsError("INVALID_DIAGNOSTIC_INPUT", "invalid"),
            "Diagnostics failed.",
            "INVALID_DIAGNOSTIC_INPUT",
            None,
        ),
        (
            ReportError("EXCEL_ROW_LIMIT_EXCEEDED", "too many rows"),
            "Excel report could not be generated.",
            "EXCEL_ROW_LIMIT_EXCEEDED",
            None,
        ),
    ],
)
def test_structured_errors_have_safe_ui_presentations(
    error: BaseException,
    title: str,
    code: str,
    stage: str | None,
) -> None:
    presentation = app.error_presentation(error)

    assert presentation.title == title
    assert presentation.code == code
    assert presentation.stage == stage


def test_unexpected_error_does_not_leak_exception_text() -> None:
    presentation = app.error_presentation(RuntimeError("secret traceback detail"))

    assert presentation.title == "Unexpected application error."
    assert presentation.code == "UNEXPECTED_APPLICATION_ERROR"
    assert "secret" not in presentation.message


def test_metrics_display_formats_values_without_mutating_source() -> None:
    metrics = pd.DataFrame(
        {
            "sku": ["NAN", "ZERO", "VALUE"],
            "ctr": [float("nan"), 0.0, 0.0125],
            "gmv": [float("nan"), 0.0, 1234.5],
            "roas": [float("nan"), 0.0, 2.5],
        }
    )
    before = metrics.copy(deep=True)

    display = app.build_metrics_display(metrics)

    assert display["ctr"].tolist() == ["—", "0.00%", "1.25%"]
    assert display["gmv"].tolist() == ["—", "$0.00", "$1,234.50"]
    assert display["roas"].tolist() == ["—", "0.00x", "2.50x"]
    pd.testing.assert_frame_equal(metrics, before)


def test_threshold_rounding_is_consistent_in_metrics_diagnostics_and_excel() -> None:
    result = run_pipeline(csv_content(make_row(sales=33.97, ad_spend=33.98)), filename="near.csv")
    assert app.build_metrics_display(result.metrics).loc[0, "roas"] == "0.9997x"
    diagnostics = app.build_diagnostics_display(result.diagnostics)
    assert diagnostics.loc[0, "actual_value"] == "0.9997x"
    assert diagnostics.loc[0, "threshold"] == "1.00x"
    assert app.build_metrics_display(pd.DataFrame({"cvr": [0.019999]})).loc[0, "cvr"] == "1.9999%"
    data = report_module.build_report_data(result)
    workbook = load_workbook(BytesIO(report_module.generate_excel_report(data)))
    for sheet, column in (("Metrics", "roas"), ("Diagnostics", "actual_value")):
        headers = [cell.value for cell in workbook[sheet][1]]
        cell = workbook[sheet][2][headers.index(column)]
        assert cell.number_format == '0.0000"x"'
        assert cell.value == pytest.approx(33.97 / 33.98)


def test_diagnostics_display_preserves_all_rows_and_source_evidence() -> None:
    result = run_pipeline(SAMPLE_PATH, group_by="sku")
    assert result.diagnostics is not None
    before = result.diagnostics.copy(deep=True)
    evidence_before = result.diagnostics.loc[0, "evidence"].copy()

    display = app.build_diagnostics_display(result.diagnostics)

    assert len(display) == len(result.diagnostics) == 11
    assert display.loc[0, "evidence"] == (
        '{"minimum_orders": 10, "orders": 20}'
    )
    no_order_codes = display.loc[
        display["sku"] == "SKU-NO-ORDER",
        "code",
    ].tolist()
    assert no_order_codes == [
        "LOW_CVR",
        "CLICKS_WITHOUT_ORDERS",
        "SPEND_WITHOUT_ORDERS",
        "LOW_ROAS",
    ]
    pd.testing.assert_frame_equal(result.diagnostics, before)
    assert result.diagnostics.loc[0, "evidence"] == evidence_before


def test_execute_analysis_runs_real_sample_and_builds_excel_once() -> None:
    artifacts = app.execute_analysis(
        SAMPLE_PATH.read_bytes(),
        filename=SAMPLE_PATH.name,
        group_by=["sku"],
    )

    assert artifacts.pipeline_result.status is PipelineStatus.SUCCESS
    assert artifacts.pipeline_result.validation.report.total_rows == 23
    assert artifacts.pipeline_result.validation.report.valid_rows == 14
    assert artifacts.pipeline_result.metrics is not None
    assert len(artifacts.pipeline_result.metrics) == 12
    assert artifacts.pipeline_result.diagnostics is not None
    assert len(artifacts.pipeline_result.diagnostics) == 11
    assert artifacts.report_data is not None
    assert artifacts.report_error is None
    assert artifacts.excel_bytes is not None
    assert artifacts.excel_bytes.startswith(b"PK")


def test_execute_analysis_preserves_pipeline_when_report_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    failure = ReportError("EXCEL_CELL_TEXT_TOO_LONG", "too long")

    def fail_report(_: object) -> bytes:
        raise failure

    monkeypatch.setattr(app, "generate_excel_report", fail_report)

    artifacts = app.execute_analysis(
        SAMPLE_PATH.read_bytes(),
        filename=SAMPLE_PATH.name,
        group_by=["sku"],
    )

    assert artifacts.pipeline_result.metrics is not None
    assert len(artifacts.pipeline_result.metrics) == 12
    assert artifacts.pipeline_result.diagnostics is not None
    assert len(artifacts.pipeline_result.diagnostics) == 11
    assert artifacts.report_data is not None
    assert artifacts.excel_bytes is None
    assert artifacts.report_error is not None
    assert artifacts.report_error.code == "EXCEL_CELL_TEXT_TOO_LONG"
    assert not any(
        record.getMessage() == "Unexpected error during Excel report generation"
        for record in caplog.records
    )


def test_unexpected_report_exception_is_logged_without_breaking_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail_report(_: object) -> bytes:
        raise RuntimeError("private report detail")

    monkeypatch.setattr(app, "generate_excel_report", fail_report)
    caplog.set_level(logging.ERROR)

    artifacts = app.execute_analysis(
        SAMPLE_PATH.read_bytes(),
        filename=SAMPLE_PATH.name,
        group_by=["sku"],
    )

    assert artifacts.pipeline_result.metrics is not None
    assert artifacts.pipeline_result.diagnostics is not None
    assert artifacts.excel_bytes is None
    assert artifacts.report_error is not None
    assert artifacts.report_error.code == "UNEXPECTED_REPORT_ERROR"
    records = [
        record
        for record in caplog.records
        if record.getMessage()
        == "Unexpected error during Excel report generation"
    ]
    assert len(records) == 1
    assert records[0].exc_info is not None
    assert isinstance(records[0].exc_info[1], RuntimeError)


def test_import_app_does_not_run_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    original_run_pipeline = app.run_pipeline

    def must_not_run(*args: object, **kwargs: object) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr(pipeline_module, "run_pipeline", must_not_run)

    try:
        importlib.reload(app)
        assert calls == []
    finally:
        app.run_pipeline = original_run_pipeline


def test_initial_ui_waits_for_upload_and_does_not_run_automatically() -> None:
    at = app_test()

    assert list(at.exception) == []
    assert at.title[0].value == app.APP_TITLE
    assert at.selectbox("analysis_level").value == app.DEFAULT_GROUP_BY_LABEL
    assert at.button("run_analysis").disabled is True
    assert [message.value for message in at.info] == [
        '上传 CSV 或 XLSX 文件开始分析。'
    ]
    assert len(at.dataframe) == 0
    assert [b.key for b in at.download_button] == ["download_demo"]
    assert at.session_state["pipeline_result"] is None
    assert at.session_state["excel_bytes"] is None


def test_28_day_demo_runs_offline_and_language_switch_only_clears_workbook():
    at = app_test()
    at.button("use_demo").click().run()
    assert not at.exception
    result = at.session_state["pipeline_result"]
    assert result.validation.report.valid_rows == 252 and not result.validation.report.issues
    assert result.overview.period["calendar_days"] == 28
    assert result.overview.period["affected_skus"] == 5
    assert result.overview.weekly["sales"][:2] == (21557.99, 24147.28)
    assert [m.value for m in at.metric[:6]] == ["$86,066.45", "$12,789.85", "6.73x", "3.91x", "6.48%", "5"]
    assert [tab.label for tab in at.tabs] == ["经营概览", "数据校验", "运营指标", "诊断信号", "Excel 报表", "AI 洞察"]
    assert at.radio("report_language").value == "中文报表"
    at.button("prepare_excel_report").click().run()
    assert workbook_from_session(at).sheetnames == ["经营概览", "校验明细", "运营指标", "诊断明细"]
    at.radio("report_language").set_value("原始字段版").run()
    assert at.session_state["excel_bytes"] is None
    assert at.session_state["pipeline_result"] is result
    prepare_excel(at)
    assert workbook_summary_values(workbook_from_session(at))["Overall", "sales"] == 86066.45
    at.button("exit_demo").click().run()
    assert at.session_state["pipeline_result"] is None and at.session_state["excel_bytes"] is None
    assert at.button("run_analysis").disabled


def test_threshold_change_discards_cached_outputs_and_reset_restores_defaults():
    at = upload_and_run("refund.csv", csv_content(make_row(refunds=2)))
    assert at.metric[4].value == "1"
    at.button("prepare_excel_report").click().run()
    assert at.session_state["excel_bytes"]
    at.session_state["ai_generation"] = "obsolete"
    at.number_input("limit_refund_rate").set_value(20.0).run()
    assert not at.exception
    assert all(at.session_state[k] is None for k in ("pipeline_result", "excel_bytes", "ai_generation"))
    at.button("run_analysis").click().run()
    assert at.metric[4].value == "0"
    next(b for b in at.button if b.label == "恢复默认阈值").click().run()
    assert not at.exception and at.number_input("limit_refund_rate").value == 10
    assert at.session_state["pipeline_result"] is None
    at.button("run_analysis").click().run()
    assert at.metric[4].value == "1"


def test_uploaded_file_is_ready_but_not_analyzed_until_button_click() -> None:
    at = app_test()
    at.file_uploader("operations_data_upload").upload(
        SAMPLE_PATH.name,
        SAMPLE_PATH.read_bytes(),
        "text/csv",
    ).run()

    assert at.button("run_analysis").disabled is False
    assert [message.value for message in at.info] == ['文件已就绪，点击“运行分析”。']
    assert len(at.dataframe) == 0
    assert at.session_state["pipeline_result"] is None


def test_excel_is_built_only_on_request_and_reused_on_rerun(monkeypatch) -> None:
    from unittest.mock import Mock

    build = Mock(wraps=report_module.build_report_data)
    export = Mock(wraps=report_module.generate_excel_report)
    monkeypatch.setattr(report_module, "build_report_data", build)
    monkeypatch.setattr(report_module, "generate_excel_report", export)
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    assert not build.called and not export.called
    prepare_excel(at)
    at.run()
    assert build.call_count == export.call_count == 1
    assert at.session_state["excel_bytes"].startswith(b"PK")
    assert len(at.download_button) == 1


def test_sample_success_ui_shows_validation_metrics_diagnostics_and_download() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())

    assert list(at.exception) == []
    assert [heading.value for heading in at.subheader] == [
        '优先处理事项',
        '数据校验',
        '运营指标',
        '诊断信号',
        'Excel 报表',
        'AI 洞察',
        '上传与配置',
    ]
    assert [(metric.label, metric.value) for metric in at.metric] == [
        ('销售额', "$6,368.22"),
        ('广告花费', "$1,675.00"),
        ('综合投产比', "3.80x"),
        ('期间退款订单比', "16.67%"),
        ('异常 SKU', "7"),
        ('原始行数', "23"),
        ('有效行数', "14"),
        ('排除行数', "9"),
        ('警告行数', "3"),
        ('致命问题数', "0"),
        ('错误问题数', "8"),
        ('警告问题数', "3"),
    ]
    assert [len(table.value) for table in at.dataframe] == [11, 12, 11]
    prepare_excel(at)
    assert len(at.download_button) == 1
    assert at.session_state["excel_bytes"].startswith(b"PK")
    assert at.session_state["download_filename"] == (
        "sample_ecommerce_data_crossborder_ops_radar.xlsx"
    )
    assert at.session_state["report_error"] is None


def test_xlsx_upload_runs_through_pipeline_without_ui_format_sniffing() -> None:
    at = upload_and_run(
        "operations.xlsx",
        xlsx_content(make_row()),
        mime_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
    )

    assert list(at.exception) == []
    assert '运营指标' in [heading.value for heading in at.subheader]
    prepare_excel(at)
    assert len(at.download_button) == 1
    assert at.session_state["pipeline_result"].metrics["sku"].tolist() == [
        "SKU-A"
    ]


def test_workbook_choice_is_required_and_switch_invalidates_cached_analysis(monkeypatch):
    from src import deepseek_provider
    from src.insight_provider import MockInsightProvider

    provider = MockInsightProvider(json.dumps({
        "version": "2", "executive_summary": "系统生成", "priority_insights": [], "overall_limitations": [],
    }))
    monkeypatch.setattr(deepseek_provider, "DeepSeekInsightProvider", lambda: provider)
    content = BytesIO()
    with pd.ExcelWriter(content, engine="openpyxl") as writer:
        pd.DataFrame(columns=REQUIRED_COLUMNS).to_excel(writer, sheet_name="Empty", index=False)
        for name, sales in [("EU", 150), ("US", 600)]:
            pd.DataFrame([make_row(sales=sales)]).to_excel(writer, sheet_name=name, index=False)
    at = app_test()
    at.file_uploader("operations_data_upload").upload("sites.xlsx", content.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet").run()
    assert not at.exception and at.button("run_analysis").disabled
    assert at.selectbox("worksheet").options == ["EU", "US"]
    at.selectbox("worksheet").select("EU").run()
    at.button("run_analysis").click().run()
    assert at.metric[0].value == "$150.00"
    signature = at.session_state["analysis_signature"]
    prepare_excel(at)
    assert workbook_summary_values(workbook_from_session(at))[("Analysis", "Worksheet")] == "EU"
    at.button("generate_ai_insights").click().run()
    assert provider.call_count == 1 and at.session_state["ai_generation"] is not None
    at.selectbox("worksheet").select("US").run()
    assert not at.exception and not at.download_button and not at.metric
    for key in ("pipeline_result", "ai_generation", "excel_bytes"):
        assert at.session_state[key] is None
    at.button("run_analysis").click().run()
    assert at.metric[0].value == "$600.00"
    assert at.session_state["analysis_signature"] != signature
    prepare_excel(at)
    summary = workbook_summary_values(workbook_from_session(at))
    assert summary[("Analysis", "Worksheet")] == "US" and summary[("Overall", "sales")] == 600
    assert provider.call_count == 1


def test_overview_keeps_period_sku_counts_and_issue_priority_across_grains():
    path = PROJECT_ROOT / "data/demo/interview_success.xlsx"
    at = upload_and_run(path.name, path.read_bytes(), group_label="Overall",
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert not at.exception
    assert [m.value for m in at.metric[:5]] == ["$35,592.98", "$4,619.00", "7.71x", "6.16%", "5"]
    assert "Demo Success" in at.text[0].value
    assert any("2026-08-17 至 2026-08-23" in item.value and "7/7 天" in item.value for item in at.caption)
    assert len(at.table[0].value) == 5
    prepare_excel(at)
    workbook = workbook_from_session(at)
    summary = workbook_summary_values(workbook)
    assert summary[("Analysis", "sku_signals")] == 9
    assert summary[("Analysis", "affected_skus")] == 5
    assert summary[("Analysis", "Detail grain")] == "Overall"
    assert summary[("Analysis", "Worksheet")] == "Demo Success"
    assert summary[("Overall", "roas")] == pytest.approx(35592.98 / 4619)
    assert summary[("Diagnostics", "Diagnostic Issues")] == len(at.session_state["pipeline_result"].diagnostics)
    tasks = [v for (section, _), v in summary.items() if section == "SKU priorities"]
    assert len(tasks) == 5 and "29 笔退款" in tasks[1] and "19.00 个百分点" in tasks[1]
    assert "SPEND_WITHOUT_ORDERS" in tasks[2] and "LOW_CVR" in tasks[2]
    cells = {(s.value, k.value): v for s, k, v in list(workbook["Summary"].rows)[1:]}
    assert cells["Analysis", "day_coverage"].number_format == report_module.PERCENTAGE_FORMAT
    assert cells["Overall", "sales"].number_format == report_module.USD_FORMAT


def test_weekly_changes_and_undefined_baselines_in_app_and_workbook() -> None:
    content = csv_content(*[make_row(
        date=f"2026-08-{i:02d}", sales=10 if i <= 7 else 15,
        ad_spend=0 if i <= 7 else 5, orders=10 if i <= 7 else 15,
    ) for i in range(1, 15)])
    at = upload_and_run("weekly.csv", content)
    assert not at.exception
    assert at.table[0].value["变化"].tolist()[:4] == ["+50.00%", "—", "—", "+5.00 个百分点"]
    prepare_excel(at)
    values = workbook_summary_values(workbook_from_session(at))
    assert values["Previous 7 days", "sales"] == 70
    assert values["Latest 7 days", "sales"] == 105
    assert values["Change (%)", "sales"] == 0.5
    assert values["Change (%)", "roas"] is None
    assert values["Change (pp)", "cvr"] == pytest.approx(5)


def test_empty_analysis_has_no_ai_or_clean_diagnosis_and_exports_issues() -> None:
    at = upload_and_run("empty.csv", csv_content(make_row(sales=-1)))
    assert not at.exception
    assert at.session_state["pipeline_result"].status is PipelineStatus.NO_VALID_ROWS
    assert ui.TEXT["no_valid_rows"] in [item.value for item in at.warning]
    assert ui.TEXT["assumed_usd"] in [item.value for item in at.caption]
    assert ui.TEXT["generate"] not in [button.label for button in at.button]
    assert ui.TEXT["no_diagnostics"] not in [item.value for item in at.info]
    assert ui.TEXT["diagnostics"] not in [item.value for item in at.subheader]
    prepare_excel(at)
    workbook = workbook_from_session(at)
    assert workbook_summary_values(workbook)[("Pipeline", "Status")] == "NO_VALID_ROWS"
    assert workbook["Validation Issues"]["B2"].value == "NEGATIVE_VALUE"


def test_mixed_currency_blocks_analysis_but_exports_the_reason() -> None:
    at = upload_and_run("mixed.csv", csv_content(
        make_row(currency="USD"), make_row(country="DE", currency="EUR"),
        columns=(*REQUIRED_COLUMNS, "currency"),
    ))
    assert not at.exception
    assert at.session_state["pipeline_result"].status is PipelineStatus.VALIDATION_FAILED
    assert at.dataframe[0].value["code"].tolist() == ["MIXED_CURRENCY"]
    assert ui.TEXT["generate"] not in [button.label for button in at.button]
    prepare_excel(at)
    workbook = workbook_from_session(at)
    assert ("Scope", "Currency") not in workbook_summary_values(workbook)
    assert workbook["Validation Issues"]["B2"].value == "MIXED_CURRENCY"


def test_ad_attribution_and_local_stock_are_consistent_in_ui_and_excel() -> None:
    at = upload_and_run("sites.csv", csv_content(
        make_row(currency="USD", ad_sales=15),
        make_row(country="DE", currency="usd", ad_sales=5, inventory=0),
        columns=(*REQUIRED_COLUMNS, "currency", "ad_sales"),
    ))
    assert not at.exception
    assert ui.TEXT["verified_usd"] in [item.value for item in at.caption]
    metrics, diagnostics = [item.value for item in at.dataframe]
    assert metrics.loc[0, "ad_sales"] == "$20.00"
    assert metrics.loc[0, "ad_roas"] == "0.20x"
    assert metrics.loc[0, "roas"] == "4.00x"
    assert diagnostics["code"].tolist() == ["LOW_AD_ROAS", "OUT_OF_STOCK"]
    assert diagnostics.iloc[1]["stock_site"] == "Amazon / DE / SKU-A · 2026-08-24"
    prepare_excel(at)
    workbook = workbook_from_session(at)
    summary = workbook_summary_values(workbook)
    assert summary[("Scope", "Currency")] == "USD (validated)"
    assert "MER" in summary[("Scope", "roas")]
    assert "广告归因销售额" in summary[("Scope", "ad_roas")]
    sheet = workbook["Metrics"]
    cells = {label.value: cell for label, cell in zip(sheet[1], sheet[2])}
    assert cells["ad_sales"].number_format == report_module.USD_FORMAT
    assert cells["ad_roas"].number_format == report_module.ROAS_FORMAT
    assert cells["ad_roas"].value == 0.2
    headers, ad, stock = list(workbook["Diagnostics"].values)
    assert ad[headers.index("metric")] == "ad_roas"
    evidence = json.loads(stock[headers.index("evidence")])
    assert evidence["country"] == "DE" and evidence["snapshot_date"] == "2026-08-24"


def test_validation_failed_ui_hides_metrics_but_keeps_excel_download() -> None:
    columns = tuple(column for column in REQUIRED_COLUMNS if column != "sku")
    at = upload_and_run(
        "missing-sku.csv",
        csv_content(make_row(), columns=columns),
    )

    assert list(at.exception) == []
    assert at.session_state["pipeline_result"].status is PipelineStatus.VALIDATION_FAILED
    assert '文件校验未通过' in at.error[0].value
    assert [heading.value for heading in at.subheader] == [
        '数据校验',
        'Excel 报表',
        '上传与配置',
    ]
    assert len(at.dataframe) == 1
    assert at.dataframe[0].value["code"].tolist() == [
        "MISSING_REQUIRED_COLUMN"
    ]
    prepare_excel(at)
    assert len(at.download_button) == 1


def test_conflicting_sales_columns_produce_a_downloadable_issue_without_metrics() -> None:
    content = csv_content(make_row(**{" Sales ": 999}), columns=(*REQUIRED_COLUMNS, " Sales "))
    at = upload_and_run("ambiguous.csv", content)
    assert at.session_state["pipeline_result"].status is PipelineStatus.VALIDATION_FAILED
    assert at.dataframe[0].value["code"].tolist() == ["DUPLICATE_COLUMN"]
    prepare_excel(at)
    workbook = workbook_from_session(at)
    assert list(workbook["Validation Issues"].values)[1][:4] == ("Fatal", "DUPLICATE_COLUMN", 1, "sales")
    assert workbook["Metrics"]["A1"].value == VALIDATION_FAILED_MESSAGE


def test_loader_error_ui_is_structured_and_clears_results() -> None:
    at = upload_and_run(
        "broken.xlsx",
        b"not an xlsx workbook",
        mime_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
    )

    assert list(at.exception) == []
    assert [error.value for error in at.error] == ['文件加载失败。']
    assert any("FILE_READ_ERROR" in markdown.value for markdown in at.markdown)
    assert at.session_state["pipeline_result"] is None
    assert len(at.dataframe) == 0
    assert len(at.download_button) == 0


def test_pipeline_error_ui_shows_code_and_stage_without_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_pipeline(*args: object, **kwargs: object) -> None:
        raise PipelineError("INVALID_STAGE_RESULT", "metrics", "invalid stage")

    monkeypatch.setattr(pipeline_module, "run_pipeline", fail_pipeline)
    at = upload_and_run("input.csv", csv_content(make_row()))

    assert list(at.exception) == []
    assert [error.value for error in at.error] == [
        '数据处理流程契约校验失败。'
    ]
    assert any(
        "INVALID_STAGE_RESULT" in markdown.value and "metrics" in markdown.value
        for markdown in at.markdown
    )
    assert at.session_state["pipeline_result"] is None
    assert len(at.download_button) == 0


@pytest.mark.parametrize(
    ("failure", "expected_title", "expected_code"),
    [
        (
            MetricsCalculationError("COUNT_AGGREGATION_OVERFLOW", "overflow"),
            '指标计算失败。',
            "COUNT_AGGREGATION_OVERFLOW",
        ),
        (
            DiagnosticsError("INVALID_DIAGNOSTIC_INPUT_VALUE", "invalid"),
            '诊断失败。',
            "INVALID_DIAGNOSTIC_INPUT_VALUE",
        ),
        (
            RuntimeError("private traceback detail"),
            '应用发生意外错误。',
            "UNEXPECTED_APPLICATION_ERROR",
        ),
    ],
)
def test_analysis_exception_ui_is_structured_without_partial_success(
    failure: Exception,
    expected_title: str,
    expected_code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_pipeline(*args: object, **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(pipeline_module, "run_pipeline", fail_pipeline)
    at = upload_and_run("input.csv", csv_content(make_row()))

    assert list(at.exception) == []
    assert [error.value for error in at.error] == [expected_title]
    assert any(expected_code in markdown.value for markdown in at.markdown)
    assert all(
        "private traceback detail" not in value
        for value in [
            *(error.value for error in at.error),
            *(markdown.value for markdown in at.markdown),
            *(caption.value for caption in at.caption),
        ]
    )
    assert at.session_state["pipeline_result"] is None
    assert len(at.download_button) == 0


def test_report_error_ui_keeps_analysis_and_disables_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_report(_: object) -> bytes:
        raise ReportError("EXCEL_ROW_LIMIT_EXCEEDED", "too many rows")

    monkeypatch.setattr(report_module, "generate_excel_report", fail_report)
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())

    prepare_excel(at)
    assert list(at.exception) == []
    assert at.session_state["pipeline_result"].metrics is not None
    assert at.session_state["pipeline_result"].diagnostics is not None
    assert '运营指标' in [heading.value for heading in at.subheader]
    assert '诊断信号' in [heading.value for heading in at.subheader]
    assert any(
        error.value == 'Excel 报表生成失败。'
        for error in at.error
    )
    assert any(
        "EXCEL_ROW_LIMIT_EXCEEDED" in markdown.value
        for markdown in at.markdown
    )
    assert len(at.download_button) == 0


def test_success_then_loader_failure_does_not_leak_previous_results() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    assert at.session_state["pipeline_result"] is not None
    prepare_excel(at)
    assert at.session_state["excel_bytes"] is not None

    at.file_uploader("operations_data_upload").upload(
        "broken.xlsx",
        b"not an xlsx workbook",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ).run()

    assert at.session_state["pipeline_result"] is None
    assert at.session_state["excel_bytes"] is None
    assert at.session_state["report_error"] is None
    assert len(at.dataframe) == 0
    assert len(at.download_button) == 0

    at.button("run_analysis").click().run(timeout=20)

    assert [error.value for error in at.error] == ['文件加载失败。']
    assert at.session_state["pipeline_result"] is None
    assert at.session_state["excel_bytes"] is None
    assert at.session_state["report_error"] is None
    assert len(at.dataframe) == 0
    assert len(at.download_button) == 0
    assert '运营指标' not in [heading.value for heading in at.subheader]
    assert '诊断信号' not in [
        heading.value for heading in at.subheader
    ]


def test_success_then_pipeline_error_and_same_session_recovery(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    original_run_pipeline = pipeline_module.run_pipeline

    def fail_pipeline(*args: object, **kwargs: object) -> None:
        raise PipelineError("RECOVERY_PIPELINE_ERROR", "metrics", "known failure")

    monkeypatch.setattr(pipeline_module, "run_pipeline", fail_pipeline)
    caplog.set_level(logging.ERROR)
    at.button("run_analysis").click().run(timeout=20)

    assert at.session_state["pipeline_result"] is None
    assert at.session_state["excel_bytes"] is None
    assert at.session_state["report_error"] is None
    assert at.session_state["analysis_error"].code == "RECOVERY_PIPELINE_ERROR"
    assert len(at.dataframe) == 0
    assert len(at.download_button) == 0
    assert not any(
        record.getMessage() == "Unexpected application error during analysis"
        for record in caplog.records
    )

    monkeypatch.setattr(
        pipeline_module,
        "run_pipeline",
        original_run_pipeline,
    )
    at.button("run_analysis").click().run(timeout=20)

    assert list(at.exception) == []
    assert at.session_state["analysis_error"] is None
    assert at.session_state["report_error"] is None
    assert at.session_state["pipeline_result"].status is PipelineStatus.SUCCESS
    assert len(at.session_state["pipeline_result"].metrics) == 12
    assert len(at.session_state["pipeline_result"].diagnostics) == 11
    prepare_excel(at)
    assert at.session_state["excel_bytes"].startswith(b"PK")
    assert len(at.download_button) == 1
    assert not any("RECOVERY_PIPELINE_ERROR" in error.value for error in at.error)


def test_unexpected_error_logs_traceback_and_clears_previous_success(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())

    def fail_pipeline(*args: object, **kwargs: object) -> None:
        raise RuntimeError("private developer detail")

    monkeypatch.setattr(pipeline_module, "run_pipeline", fail_pipeline)
    caplog.set_level(logging.ERROR)
    at.button("run_analysis").click().run(timeout=20)

    assert at.session_state["pipeline_result"] is None
    assert at.session_state["excel_bytes"] is None
    assert at.session_state["report_error"] is None
    assert at.session_state["analysis_error"].code == (
        "UNEXPECTED_APPLICATION_ERROR"
    )
    assert len(at.dataframe) == 0
    assert len(at.download_button) == 0
    ui_text = [
        *(error.value for error in at.error),
        *(markdown.value for markdown in at.markdown),
        *(caption.value for caption in at.caption),
    ]
    assert all("private developer detail" not in value for value in ui_text)
    assert all("RuntimeError" not in value for value in ui_text)
    assert all("Traceback" not in value for value in ui_text)
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "Unexpected application error during analysis"
    ]
    assert len(records) == 1
    assert records[0].exc_info is not None
    assert isinstance(records[0].exc_info[1], RuntimeError)


def test_report_error_then_same_input_success_clears_error_and_restores_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_generate_excel_report = report_module.generate_excel_report

    def fail_report(_: object) -> bytes:
        raise ReportError("RECOVERY_REPORT_ERROR", "known report failure")

    monkeypatch.setattr(report_module, "generate_excel_report", fail_report)
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())

    prepare_excel(at)
    assert at.session_state["pipeline_result"].status is PipelineStatus.SUCCESS
    assert len(at.session_state["pipeline_result"].metrics) == 12
    assert len(at.session_state["pipeline_result"].diagnostics) == 11
    assert at.session_state["excel_bytes"] is None
    assert at.session_state["report_error"].code == "RECOVERY_REPORT_ERROR"
    assert len(at.download_button) == 0

    monkeypatch.setattr(
        report_module,
        "generate_excel_report",
        original_generate_excel_report,
    )
    prepare_excel(at)

    assert list(at.exception) == []
    assert at.session_state["analysis_error"] is None
    assert at.session_state["report_error"] is None
    assert at.session_state["excel_bytes"].startswith(b"PK")
    assert len(at.download_button) == 1
    assert not any("RECOVERY_REPORT_ERROR" in error.value for error in at.error)


def test_same_uploaded_file_can_run_twice_without_pointer_consumption() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    first_signature = at.session_state["analysis_signature"]
    first_metrics = at.session_state["pipeline_result"].metrics.copy(deep=True)
    first_diagnostics = at.session_state["pipeline_result"].diagnostics.copy(
        deep=True
    )
    prepare_excel(at)
    assert at.session_state["excel_bytes"].startswith(b"PK")

    at.button("run_analysis").click().run(timeout=20)

    assert list(at.exception) == []
    assert at.session_state["analysis_signature"] == first_signature
    assert at.session_state["pipeline_result"].status is PipelineStatus.SUCCESS
    pd.testing.assert_frame_equal(
        at.session_state["pipeline_result"].metrics,
        first_metrics,
    )
    pd.testing.assert_frame_equal(
        at.session_state["pipeline_result"].diagnostics,
        first_diagnostics,
    )
    prepare_excel(at)
    assert at.session_state["excel_bytes"].startswith(b"PK")
    assert len(at.download_button) == 1


def test_upload_change_invalidates_old_analysis_state() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    assert len(at.dataframe) == 3
    old_signature = at.session_state["analysis_signature"]

    at.file_uploader("operations_data_upload").upload(
        "new.csv",
        csv_content(make_row(sku="SKU-NEW")),
        "text/csv",
    ).run()

    assert [message.value for message in at.info] == ['文件已就绪，点击“运行分析”。']
    assert len(at.dataframe) == 0
    assert len(at.download_button) == 0
    assert at.session_state["pipeline_result"] is None
    assert at.session_state["analysis_signature"] is None
    assert at.session_state["excel_bytes"] is None
    assert at.session_state["report_error"] is None
    assert at.session_state["analysis_error"] is None
    assert at.session_state["download_filename"] is None
    assert old_signature is not None


def test_group_by_change_invalidates_old_analysis_state() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    assert len(at.dataframe[1].value) == 12

    at.selectbox("analysis_level").select("Overall").run()

    assert [message.value for message in at.info] == ['文件已就绪，点击“运行分析”。']
    assert len(at.dataframe) == 0
    assert len(at.download_button) == 0
    assert at.session_state["pipeline_result"] is None
    assert at.session_state["analysis_signature"] is None
    assert at.session_state["excel_bytes"] is None
    assert at.session_state["report_error"] is None
    assert at.session_state["analysis_error"] is None
    assert at.session_state["download_filename"] is None


def test_group_by_change_can_be_rerun_at_new_grain() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    at.selectbox("analysis_level").select("Overall").run()
    at.button("run_analysis").click().run(timeout=20)

    assert list(at.exception) == []
    assert len(at.dataframe[1].value) == 1
    assert at.session_state["pipeline_result"].metrics.columns[0] == "impressions"


def test_group_by_change_replaces_sku_workbook_with_overall_workbook() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    prepare_excel(at)
    sku_bytes = at.session_state["excel_bytes"]
    sku_workbook = workbook_from_session(at)

    assert sku_workbook["Metrics"].max_row == 13
    assert sku_workbook["Metrics"]["A1"].value == "sku"

    at.selectbox("analysis_level").select("Overall").run()

    assert at.session_state["excel_bytes"] is None
    assert len(at.download_button) == 0
    assert len(at.dataframe) == 0
    assert [message.value for message in at.info] == ['文件已就绪，点击“运行分析”。']

    at.button("run_analysis").click().run(timeout=20)
    prepare_excel(at)
    overall_workbook = workbook_from_session(at)
    overall_summary = workbook_summary_values(overall_workbook)

    assert at.session_state["excel_bytes"] != sku_bytes
    assert overall_workbook["Metrics"].max_row == 2
    assert overall_workbook["Metrics"]["A1"].value == "impressions"
    assert overall_summary[("Pipeline", "Status")] == "SUCCESS"
    assert overall_summary[("Metrics", "Metrics Groups")] == 1
    assert len(at.download_button) == 1


def test_success_workbook_is_replaced_by_current_fatal_workbook() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    prepare_excel(at)
    success_bytes = at.session_state["excel_bytes"]
    columns = tuple(column for column in REQUIRED_COLUMNS if column != "sku")

    at.file_uploader("operations_data_upload").upload(
        "fatal.csv",
        csv_content(make_row(), columns=columns),
        "text/csv",
    ).run()

    assert at.session_state["excel_bytes"] is None
    assert len(at.download_button) == 0

    at.button("run_analysis").click().run(timeout=20)
    prepare_excel(at)
    fatal_workbook = workbook_from_session(at)
    fatal_summary = workbook_summary_values(fatal_workbook)
    validation_sheet = fatal_workbook["Validation Issues"]
    headers = [cell.value for cell in validation_sheet[1]]
    code_column = headers.index("code") + 1
    fatal_codes = [
        validation_sheet.cell(row=row, column=code_column).value
        for row in range(2, validation_sheet.max_row + 1)
    ]

    assert at.session_state["pipeline_result"].status is (
        PipelineStatus.VALIDATION_FAILED
    )
    assert at.session_state["excel_bytes"] != success_bytes
    assert fatal_summary[("Pipeline", "Status")] == "VALIDATION_FAILED"
    assert "MISSING_REQUIRED_COLUMN" in fatal_codes
    assert fatal_workbook["Metrics"]["A1"].value == VALIDATION_FAILED_MESSAGE
    assert (
        fatal_workbook["Diagnostics"]["A1"].value
        == VALIDATION_FAILED_MESSAGE
    )
    assert len(at.download_button) == 1
    assert '运营指标' not in [heading.value for heading in at.subheader]
    assert '诊断信号' not in [
        heading.value for heading in at.subheader
    ]


def test_lightweight_large_tables_render_all_rows_without_html_conversion() -> None:
    rows = [
        make_row(
            sku=f"SKU-{index:04d}",
            impressions=1000,
            clicks=0,
            orders=0,
            units_sold=0,
            sales=0,
            ad_spend=0,
            refunds=0,
            inventory=10,
        )
        for index in range(1000)
    ]

    at = upload_and_run("large.csv", csv_content(*rows))

    assert list(at.exception) == []
    assert [len(table.value) for table in at.dataframe] == [1000, 1000]
    assert len(at.session_state["pipeline_result"].metrics) == 1000
    assert len(at.session_state["pipeline_result"].diagnostics) == 1000
    prepare_excel(at)
    assert at.session_state["excel_bytes"].startswith(b"PK")
    assert len(at.download_button) == 1


def test_no_diagnostics_ui_uses_explicit_empty_state() -> None:
    normal = make_row(
        impressions=100,
        clicks=10,
        orders=1,
        units_sold=1,
        sales=20.0,
        ad_spend=5.0,
        refunds=0,
        inventory=10,
    )
    at = upload_and_run("normal.csv", csv_content(normal))

    assert list(at.exception) == []
    assert any(
        '当前数据未触发本次设定的阈值下的诊断信号' in message.value
        for message in at.info
    )
    assert len(at.dataframe) == 1
    prepare_excel(at)
    assert len(at.download_button) == 1



def test_chinese_table_headers_and_csv_source_remain_separate() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    assert list(at.exception) == []
    result = at.session_state["pipeline_result"]
    report = report_module.build_report_data(result)
    before = deepcopy(result.diagnostics.to_dict("records"))
    expected = [
        report.validation_issues,
        app.build_metrics_display(result.metrics),
        app.build_diagnostics_display(result.diagnostics),
    ]
    for table, original in zip(at.dataframe, expected):
        # This Arrow payload supplies the built-in CSV exporter, not Styler text.
        source = convert_arrow_bytes_to_pandas_df(table.proto.arrow_data.data)
        expected_source = convert_arrow_bytes_to_pandas_df(convert_pandas_df_to_arrow_bytes(original))
        pd.testing.assert_frame_equal(source, expected_source)
        assert list(source.columns) == list(original.columns)
        assert source.to_csv(index=False) == original.to_csv(index=False)
        config = json.loads(table.proto.columns)
        for name in original.columns:
            expected_label = ui.FIELD_LABELS[name]
            if name == "code":
                expected_label = "校验代码" if "level" in original else "诊断代码"
            assert config[name]["label"] == expected_label
    validation_display = convert_arrow_bytes_to_pandas_df(
        at.dataframe[0].proto.arrow_data.styler.display_values
    )
    assert set(validation_display["level"]) <= {"致命错误", "错误", "警告"}
    assert set(at.dataframe[0].value["level"]) <= {"Fatal", "Error", "Warning"}
    diagnostic_display = convert_arrow_bytes_to_pandas_df(
        at.dataframe[2].proto.arrow_data.styler.display_values
    )
    assert "转化率偏低" in " ".join(diagnostic_display["message"])
    assert at.dataframe[2].value["evidence"].equals(expected[2]["evidence"])
    assert json.dumps(result.diagnostics.to_dict("records"), sort_keys=True, default=str) == json.dumps(before, sort_keys=True, default=str)
    at.run()
    assert list(at.exception) == []
    pd.testing.assert_frame_equal(at.dataframe[0].value, expected[0])


@pytest.mark.parametrize("option,limit", [
    ("styler.render.max_elements", 1),
    ("styler.render.max_rows", 1),
    ("styler.render.max_columns", 1),
])
def test_table_limit_fallback_preserves_every_row_and_csv_value(option: str, limit: int) -> None:
    with pd.option_context(option, limit):
        at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    assert list(at.exception) == []
    assert [len(table.value) for table in at.dataframe] == [11, 12, 11]
    assert "保留原始单元格值" in " ".join(item.value for item in at.caption)
    assert at.dataframe[0].proto.arrow_data.styler.display_values == b""
    assert at.dataframe[2].proto.arrow_data.styler.display_values == b""
    assert json.loads(at.dataframe[2].proto.columns)["message"]["label"] == "说明"
    assert not any("<table" in item.value for item in at.markdown)
    report = report_module.build_report_data(at.session_state["pipeline_result"])
    pd.testing.assert_frame_equal(at.dataframe[0].value, report.validation_issues)


@pytest.mark.parametrize("code", sorted(ui.ERROR_MESSAGES))
def test_deterministic_error_ui_never_uses_raw_message(code: str) -> None:
    def render(code: str):
        import app
        app._render_error(app.ErrorPresentation(
            title="File could not be loaded.", code=code,
            message="SECRET_RAW_EXCEPTION_PROMPT_KEY", stage="loader",
        ))
    at = AppTest.from_function(render, args=(code,)).run()
    assert list(at.exception) == []
    text = " ".join(item.value for items in (at.error, at.caption, at.markdown) for item in items)
    assert ui.ERROR_MESSAGES[code] in text
    assert "SECRET_RAW_EXCEPTION_PROMPT_KEY" not in text
    assert code in text


@pytest.mark.parametrize("code,visible", [("FUTURE_ERROR", True), ("<SECRET_CODE>", False), ("SECRET\nCODE", False)])
def test_unknown_error_uses_safe_fallback_without_untrusted_title_or_stage(code: str, visible: bool) -> None:
    def render(code: str):
        import app
        app._render_error(app.ErrorPresentation(
            title="SECRET_TITLE", code=code, message="SECRET_MESSAGE", stage="SECRET_STAGE",
        ))
    at = AppTest.from_function(render, args=(code,)).run()
    assert list(at.exception) == []
    text = " ".join(item.value for items in (at.error, at.caption, at.markdown) for item in items)
    assert "未能完成本次分析。" in text
    for marker in ("SECRET_TITLE", "SECRET_MESSAGE", "SECRET_STAGE"):
        assert marker not in text
    assert (code in text) is visible


def test_app_owned_keys_are_stable_and_group_display_does_not_change_value() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes(), group_label="Overall")
    assert at.file_uploader("operations_data_upload").label == "运营数据"
    assert at.selectbox("analysis_level").label == "分析维度"
    assert at.selectbox("analysis_level").value == "Overall"
    assert at.selectbox("analysis_level").options[0] == "整体"
    assert at.button("run_analysis").label == "运行分析"
    prepare_excel(at)
    assert at.download_button("download_excel_report").label == "下载 Excel 报表"
    signature = at.session_state["analysis_signature"]
    assert signature == app.build_analysis_signature(SAMPLE_PATH.read_bytes(), SAMPLE_PATH.name, None)
    at.run()
    assert at.session_state["analysis_signature"] == signature


def test_known_old_app_owned_english_phrases_are_absent() -> None:
    at = upload_and_run(SAMPLE_PATH.name, SAMPLE_PATH.read_bytes())
    text = " ".join(
        str(item.value) for items in (at.title, at.subheader, at.caption, at.info, at.warning, at.error, at.markdown)
        for item in items
    ) + " ".join(button.label for button in at.button)
    for phrase in (
        "Upload and configuration", "Run Analysis", "Generate AI Insights", "Raw Rows",
        "Diagnostic Signals", "Demo Default Thresholds", "Optional interpretation powered",
        "aggregated group(s)", "validation warning issue(s)",
    ):
        assert phrase not in text
    assert "CrossBorder Ops Radar" in text
    assert "DeepSeek" in text
