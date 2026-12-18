"""Streamlit application layer for CrossBorder Ops Radar."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from datetime import date, datetime
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any

import pandas as pd
import streamlit as st

from src import ui_text as ui
from src.config import DEFAULT_THRESHOLDS, REQUIRED_COLUMNS, Thresholds

from src.deepseek_provider import DeepSeekInsightProvider
from src.diagnostics import DiagnosticsError
from src.insight_prompt import (
    InsightOutput,
    InsightOutputError,
    InsightPromptError,
    build_generation_context,
)
from src.insight_provider import InsightProviderError, generate_insight_with_metadata
from src.insights import InsightContextError
from src.loader import DataLoadError, excel_sheet_names
from src.metrics import MetricsCalculationError
from src.overview import PERCENTAGE_COLUMNS, WEEKLY_METRICS, format_ratio
from src.pipeline import PipelineError, PipelineResult, PipelineStatus, run_pipeline
from src.report import (
    COUNT_COLUMNS,
    USD_COLUMNS,
    ReportData,
    ReportError,
    build_report_data,
    generate_excel_report,
    validation_issues_dataframe,
)

logger = logging.getLogger(__name__)

APP_TITLE = "CrossBorder Ops Radar"
APP_SUBTITLE = (
    ui.TEXT["subtitle"]
)
DEFAULT_GROUP_BY_LABEL = "SKU"
DOWNLOAD_MIME = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)
DEFAULT_DOWNLOAD_FILENAME = "crossborder_ops_radar_report.xlsx"
DOWNLOAD_FILENAME_SUFFIX = "_crossborder_ops_radar.xlsx"
MAX_DOWNLOAD_FILENAME_BYTES = 180

GROUP_BY_OPTIONS: dict[str, list[str] | None] = {
    "Overall": None,
    "SKU": ["sku"],
    "Marketplace": ["marketplace"],
    "Country": ["country"],
    "Marketplace + Country": ["marketplace", "country"],
    "Marketplace + Country + SKU": ["marketplace", "country", "sku"],
    "Date + Marketplace + Country + SKU": [
        "date",
        "marketplace",
        "country",
        "sku",
    ],
}

_ANALYSIS_SESSION_DEFAULTS: dict[str, Any] = {
    "analysis_signature": None,
    "pipeline_result": None,
    "excel_bytes": None,
    "report_error": None,
    "analysis_error": None,
    "download_filename": None,
}

_SESSION_DEFAULTS: dict[str, Any] = {
    **_ANALYSIS_SESSION_DEFAULTS,
    "ai_generation": None,
    "ai_coverage": None,
    "ai_error": None,
}

_ROOT = Path(__file__).resolve().parent
_DEMO_FILE = _ROOT / "data/demo/operations_28d.xlsx"
_APP_STYLES = (_ROOT / "src/dashboard.css").read_text(encoding="utf-8")


@dataclass(frozen=True)
class ErrorPresentation:
    """Safe, structured error content suitable for the application UI."""

    title: str
    code: str
    message: str
    stage: str | None = None


@dataclass(frozen=True)
class AnalysisArtifacts:
    """One completed Pipeline run and its independently generated report."""

    pipeline_result: PipelineResult
    report_data: ReportData | None
    excel_bytes: bytes | None
    report_error: ErrorPresentation | None


def resolve_group_by(label: str) -> list[str] | None:
    """Resolve one fixed UI label to the Metrics API parameter."""

    if label not in GROUP_BY_OPTIONS:
        raise ValueError(f"Unknown analysis level: {label}")
    dimensions = GROUP_BY_OPTIONS[label]
    return None if dimensions is None else dimensions.copy()


def build_analysis_signature(
    file_bytes: bytes,
    filename: str,
    group_by: list[str] | None,
    sheet_name: str | None = None,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> str:
    """Bind cached results to the upload, worksheet and grain."""

    digest = hashlib.sha256()
    digest.update(file_bytes)
    digest.update(b"\x00")
    digest.update(filename.encode("utf-8", errors="surrogatepass"))
    digest.update(b"\x00")
    digest.update(
        json.dumps(group_by, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )
    if sheet_name is not None:
        digest.update(b"\x00")
        digest.update(sheet_name.encode("utf-8"))
    digest.update(json.dumps(asdict(thresholds), sort_keys=True).encode())
    return digest.hexdigest()


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text within a UTF-8 byte budget without splitting a character."""

    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def build_download_filename(filename: str | None) -> str:
    """Return a deterministic, path-safe XLSX download filename."""

    if not filename:
        return DEFAULT_DOWNLOAD_FILENAME
    basename = str(filename).replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem = Path(basename).stem.strip().strip("._-")
    safe_stem = re.sub(r"[^\w.-]+", "_", stem, flags=re.UNICODE).strip("._-")
    stem_byte_budget = MAX_DOWNLOAD_FILENAME_BYTES - len(
        DOWNLOAD_FILENAME_SUFFIX.encode("utf-8")
    )
    safe_stem = _truncate_utf8(safe_stem, stem_byte_budget).strip("._-")
    if not safe_stem:
        return DEFAULT_DOWNLOAD_FILENAME
    return f"{safe_stem}{DOWNLOAD_FILENAME_SUFFIX}"


def error_presentation(error: BaseException) -> ErrorPresentation:
    """Map frozen backend exceptions to safe, non-traceback UI content."""

    if isinstance(error, DataLoadError):
        return ErrorPresentation(
            title="File could not be loaded.",
            code=error.code,
            message=error.message,
        )
    if isinstance(error, PipelineError):
        return ErrorPresentation(
            title="Internal pipeline contract error.",
            code=error.code,
            message=error.message,
            stage=error.stage,
        )
    if isinstance(error, MetricsCalculationError):
        return ErrorPresentation(
            title="Metrics calculation failed.",
            code=error.code,
            message=error.message,
        )
    if isinstance(error, DiagnosticsError):
        return ErrorPresentation(
            title="Diagnostics failed.",
            code=error.code,
            message=error.message,
        )
    if isinstance(error, ReportError):
        return ErrorPresentation(
            title="Excel report could not be generated.",
            code=error.code,
            message=error.message,
        )
    return ErrorPresentation(
        title="Unexpected application error.",
        code="UNEXPECTED_APPLICATION_ERROR",
        message="The analysis could not be completed.",
    )


def execute_analysis(
    file_bytes: bytes,
    *,
    filename: str,
    group_by: list[str] | None,
    sheet_name: str | None = None,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> AnalysisArtifacts:
    """Run analysis and export together for callers requesting both artifacts."""

    pipeline_result = run_pipeline(
        file_bytes,
        filename=filename,
        group_by=group_by,
        sheet_name=sheet_name,
        thresholds=thresholds,
    )
    return _prepare_report(pipeline_result)


def _prepare_report(pipeline_result: PipelineResult, *, chinese: bool = False) -> AnalysisArtifacts:
    """Export an already computed analysis, including failed validation reports."""
    report_data: ReportData | None = None
    try:
        report_data = build_report_data(pipeline_result)
        excel_bytes = generate_excel_report(report_data, chinese=True) if chinese else generate_excel_report(report_data)
        report_error = None
    except ReportError as error:
        excel_bytes = None
        report_error = error_presentation(error)
    except Exception:
        logger.exception("Unexpected error during Excel report generation")
        excel_bytes = None
        report_error = ErrorPresentation(
            title="Excel report could not be generated.",
            code="UNEXPECTED_REPORT_ERROR",
            message="An unexpected error occurred while generating the Excel report.",
        )
    return AnalysisArtifacts(
        pipeline_result=pipeline_result,
        report_data=report_data,
        excel_bytes=excel_bytes,
        report_error=report_error,
    )


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (str, bytes, bytearray, date, datetime)):
        return False
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _format_metric_value(metric: str, value: Any, limits: Thresholds = DEFAULT_THRESHOLDS) -> str:
    if _is_missing(value):
        return "—"
    if metric in PERCENTAGE_COLUMNS or metric in ("roas", "ad_roas"):
        return format_ratio(metric, float(value), getattr(limits, metric, None))
    if metric in USD_COLUMNS:
        return f"${float(value):,.2f}"
    if metric in COUNT_COLUMNS:
        return f"{int(value):,}"
    return str(value)


def build_metrics_display(metrics: pd.DataFrame, limits: Thresholds = DEFAULT_THRESHOLDS) -> pd.DataFrame:
    """Create a display-only copy with explicit NaN and metric formatting."""

    display = metrics.copy(deep=True)
    for column in display.columns:
        if column in PERCENTAGE_COLUMNS | USD_COLUMNS | {"roas", "ad_roas"}:
            display[column] = display[column].map(
                lambda value, metric=column: _format_metric_value(metric, value, limits)
            )
    return display


def _evidence_text(value: Any) -> str:
    if _is_missing(value):
        return "—"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def build_diagnostics_display(diagnostics: pd.DataFrame, limits: Thresholds = DEFAULT_THRESHOLDS) -> pd.DataFrame:
    """Create a display-only copy without changing diagnostic row order."""

    display = diagnostics.copy(deep=True)
    if "evidence" in display.columns:
        sites = display["evidence"].map(
            lambda item: (
                f"{item['marketplace']} / {item['country']} / {item['sku']} · {item['snapshot_date']}"
                if isinstance(item, dict) and {"marketplace", "country", "sku", "snapshot_date"} <= item.keys()
                else ""
            )
        )
        if sites.ne("").any():
            display.insert(display.columns.get_loc("evidence"), "stock_site", sites)
        display["evidence"] = display["evidence"].map(_evidence_text)
    if {
        "metric",
        "actual_value",
        "threshold",
    }.issubset(display.columns):
        metrics = [str(value) for value in display["metric"].tolist()]
        for column in ("actual_value", "threshold"):
            display[column] = pd.Series(
                [
                    _format_metric_value(metric, value, limits)
                    for metric, value in zip(metrics, display[column].tolist())
                ],
                index=display.index,
                dtype="object",
            )
    return display


def _initialize_session_state() -> None:
    for key, value in _SESSION_DEFAULTS.items():
        if key not in st.session_state:
            st.session_state[key] = value


def _clear_analysis_state() -> None:
    for key, value in _ANALYSIS_SESSION_DEFAULTS.items():
        st.session_state[key] = value


def _clear_ai_state() -> None:
    st.session_state.ai_generation = None
    st.session_state.ai_coverage = None
    st.session_state.ai_error = None


def _sync_analysis_signature(current_signature: str | None) -> None:
    previous_signature = st.session_state.analysis_signature
    if previous_signature is not None and previous_signature != current_signature:
        _clear_analysis_state()
        _clear_ai_state()


def _ai_error_message(code: object) -> str:
    if isinstance(code, str):
        return ui.AI_ERROR_MESSAGES.get(code, ui.AI_ERROR_FALLBACK)
    return ui.AI_ERROR_FALLBACK


def _run_ai_generation(result: PipelineResult) -> None:
    try:
        context = build_generation_context(result)
        provider = DeepSeekInsightProvider()
        generation = generate_insight_with_metadata(context, provider=provider)
    except (InsightContextError, InsightPromptError, InsightOutputError, InsightProviderError) as error:
        st.session_state.ai_error = _ai_error_message(error.code)
    except Exception:
        # Provider exceptions can contain request data or credentials.
        logger.error("Unexpected failure during AI insight generation")
        st.session_state.ai_error = ui.AI_ERROR_FALLBACK
    else:
        st.session_state.ai_generation = generation
        scope = context.analysis_scope
        st.session_state.ai_coverage = (
            ui.TEXT["ai_coverage"].format(**scope)
            if "total_metric_group_count" in scope else None
        )
        st.session_state.ai_error = None


def _format_ai_scope(scope: dict[str, Any]) -> str:
    if not scope:
        return ui.GROUP_LABELS["Overall"]
    return " · ".join(
        f"{ui.SCOPE_LABELS.get(dimension, ui.TEXT['unknown_field'])}: "
        f"{value}"
        for dimension, value in scope.items()
    )


def _render_ai_output(output: InsightOutput) -> None:
    st.markdown('#### ' + ui.TEXT['summary'])
    st.text(output.executive_summary)

    st.markdown('#### ' + ui.TEXT['priority'])
    if not output.priority_insights:
        st.info(ui.TEXT['no_priority'])
    for insight in output.priority_insights:
        with st.expander(_format_ai_scope(insight.scope)):
            st.caption(ui.TEXT["confidence"].format(value=ui.CONFIDENCE_LABELS[insight.confidence]))
            st.markdown('**' + ui.TEXT['observation'] + "**")
            st.text(insight.observation)
            st.markdown('**' + ui.TEXT['evidence_codes'] + "**")
            st.markdown(
                " · ".join(f"`{code}`" for code in insight.evidence_codes)
            )
            if insight.possible_explanations:
                st.markdown('**' + ui.TEXT['explanations'] + "**")
                for explanation in insight.possible_explanations:
                    st.text(f"• {explanation}")
            if insight.recommended_checks:
                st.markdown('**' + ui.TEXT['checks'] + "**")
                for check in insight.recommended_checks:
                    st.text(f"• {check}")

    if output.overall_limitations:
        st.markdown('#### ' + ui.TEXT['limitations'])
        for limitation in output.overall_limitations:
            st.markdown(f"- {limitation}")


def _render_ai_section(result: PipelineResult) -> None:
    if result.status is not PipelineStatus.SUCCESS:
        return

    st.subheader(ui.TEXT["ai"])
    st.caption(ui.TEXT["ai_help"])
    st.info(ui.TEXT["ai_limits"])

    generation = st.session_state.ai_generation
    label = ui.TEXT["generate"] if generation is None else ui.TEXT["regenerate"]
    if st.button(label, key="generate_ai_insights"):
        with st.spinner(ui.TEXT["generating"]):
            _run_ai_generation(result)
        if st.session_state.ai_error is None:
            st.rerun()

    error_message = st.session_state.ai_error
    if error_message:
        if generation is None:
            st.error(error_message)
        else:
            st.warning(ui.TEXT["regeneration_failed"].format(message=error_message))
    if generation is not None:
        if st.session_state.ai_coverage:
            st.info(st.session_state.ai_coverage)
        _render_ai_output(generation.output)
        usage = generation.usage
        if usage is not None:
            st.caption(ui.TEXT["usage_counts"].format(
                prompt=usage.prompt_tokens,
                completion=usage.completion_tokens,
                total=usage.total_tokens,
            ))


def _render_error(error: ErrorPresentation) -> None:
    # Only controlled titles, stable codes and stages may reach the UI.
    # ErrorPresentation remains unchanged; its raw message is never rendered.
    title = error.title if type(error.title) is str else ""
    st.error(ui.ERROR_TITLES.get(title, ui.ERROR_TITLES["Unexpected application error."]))
    code = error.code
    valid_code = type(code) is str and re.fullmatch(r"[A-Z][A-Z0-9_]*", code) is not None
    if valid_code:
        details = ui.TEXT["error_code"].format(code=code)
        if type(error.stage) is str and error.stage in {
            "loader", "validator", "validation", "metrics", "diagnostics", "report"
        }:
            details += ui.TEXT["error_stage"].format(stage=error.stage)
        st.markdown(details)
    st.caption(ui.ERROR_MESSAGES.get(code, ui.ERROR_FALLBACK) if valid_code else ui.ERROR_FALLBACK)


def _table_column_config(columns: object, table_kind: str) -> dict[str, Any]:
    """Keep Arrow/CSV names intact; labels only affect the visible header."""
    return {
        column: st.column_config.Column(
            label=(
                ui.TABLE_CODE_LABELS[table_kind]
                if column == "code" and table_kind in ui.TABLE_CODE_LABELS
                else ui.FIELD_LABELS.get(column, column)
            ),
            help=ui.METRIC_HELP.get(column),
        )
        for column in columns
    }


def _table_cell_display(frame: pd.DataFrame, table_kind: str) -> Any:
    """Style controlled text without changing the data used by built-in CSV.

    Never raise a Styler size limit or allow its row/column trimming to hide data.
    Metrics retain their existing number formatting and need only header labels.
    """
    if table_kind == "metrics" or frame.empty:
        return frame
    max_rows = pd.get_option("styler.render.max_rows")
    max_columns = pd.get_option("styler.render.max_columns")
    if (
        frame.size > pd.get_option("styler.render.max_elements")
        or (max_rows is not None and len(frame) > max_rows)
        or (max_columns is not None and len(frame.columns) > max_columns)
        or not frame.index.is_unique
    ):
        return frame
    style = frame.style.set_uuid("radar_" + table_kind)
    for column, labels in (
        ("level", ui.LEVEL_LABELS), ("severity", ui.LEVEL_LABELS),
        ("field", ui.FIELD_LABELS), ("metric", ui.FIELD_LABELS),
    ):
        if column in frame:
            style.format(
                lambda value, labels=labels: (
                    labels.get(value, value) if isinstance(value, str) else value
                ),
                subset=[column], na_rep="—",
            )
    if "message" in frame and "code" in frame:
        # Group by controlled code/field facts, never by the original prose.
        groups: dict[str, list[Any]] = {}
        for index, row in frame.iterrows():
            code = row["code"]
            if table_kind == "validation":
                field = row.get("field")
                label = ui.FIELD_LABELS.get(field, ui.TEXT["unknown_field"])
                template = ui.VALIDATION_MESSAGES.get(code, ui.TEXT["unknown_issue"])
                message = template.format(field=label)
            else:
                message = ui.DIAGNOSTIC_MESSAGES.get(code, ui.TEXT["unknown_issue"])
            groups.setdefault(message, []).append(index)
        for message, indexes in groups.items():
            style.format(
                lambda _value, message=message: message,
                subset=pd.IndexSlice[indexes, ["message"]],
            )
    return style


def _render_table(frame: pd.DataFrame, table_kind: str, *, height: int) -> None:
    display = _table_cell_display(frame, table_kind)
    if display is frame and table_kind != "metrics" and not frame.empty:
        st.caption(ui.TEXT["large_table"])
        with st.expander(ui.TEXT["legend"]):
            labels = (
                ui.VALIDATION_MESSAGES if table_kind == "validation"
                else ui.DIAGNOSTIC_LABELS
            )
            st.text("\n".join(
                f"{code}：{label.format(field=ui.TEXT['unknown_field'])}"
                for code, label in labels.items()
            ))
            st.text(" · ".join(f"{key}：{value}" for key, value in ui.LEVEL_LABELS.items()))
    st.dataframe(
        display,
        column_config=_table_column_config(frame.columns, table_kind),
        hide_index=True,
        width="stretch",
        height=height,
    )


def _render_overview(result: PipelineResult) -> None:
    overview = result.overview
    assert overview is not None
    report = result.validation.report
    if report.excluded_rows or report.warning_rows:
        st.warning(f"排除 {report.excluded_rows:,} 行，{report.warning_rows:,} 行有警告。请查看「数据校验」后再解读指标。")
    currency = "USD" if "currency" in result.validation.clean_data else "未提供币种，按 USD 计算"
    period, totals = overview.period, overview.totals
    st.caption(
        f"{period['start']} 至 {period['end']} · 有效日期 {period['observed_days']}/{period['calendar_days']} 天"
        f"（{period['day_coverage']:.1%}） · 有效行 {period['valid_row_rate']:.1%}"
        f" · 共 {period['sku_count']:,} 个 SKU · {currency}"
        + (" · 已自定义阈值" if overview.thresholds != DEFAULT_THRESHOLDS else "")
    )
    indicators = [("销售额", "sales"), ("广告花费", "ad_spend"), ("综合投产比", "roas")]
    if "ad_roas" in totals:
        indicators.append(("广告 ROAS", "ad_roas"))
    indicators.append(("期间退款订单比", "refund_rate"))
    columns = st.container(key="kpi_strip").columns(len(indicators) + 1)
    for col, (label, key) in zip(columns, indicators):
        col.metric(label, _format_metric_value(key, totals[key], overview.thresholds))
    columns[-1].metric("异常 SKU", f"{period['affected_skus']:,}")

    weekly = overview.weekly
    if "reason" in weekly:
        st.caption(weekly["reason"])
    else:
        with st.expander("周环比 · 最近 7 天与前 7 天"):
            rows = []
            for key in WEEKLY_METRICS:
                before, after, change = weekly[key]
                delta = "—"
                if change is not None:
                    delta = f"{change:+.2f} 个百分点" if key in PERCENTAGE_COLUMNS else f"{change:+.2%}"
                rows.append({
                    "指标": ui.FIELD_LABELS[key], weekly["previous"]: _format_metric_value(key, before, overview.thresholds),
                    weekly["current"]: _format_metric_value(key, after, overview.thresholds), "变化": delta,
                })
            st.container(key="comparison").table(pd.DataFrame(rows).set_index("指标"))
            st.caption("以最新有效日为截止日。缺少分母或上期基数为零时，无法计算的变化显示为 —。")

    st.subheader("优先处理事项")
    tasks = overview.priorities
    if not tasks:
        st.caption("按全周期 SKU 分析，未触发本次阈值。")
        return
    st.caption(
        f"全周期按 SKU 归并 · {period['sku_signals']:,} 条信号归为 {len(tasks):,} 项"
        " · 同级按广告花费、销售额降序。断货按站点列出，明细按所选维度计算。"
    )
    st.container(key="priority_list").table(pd.DataFrame([{
        "优先级": "**高**" if task["priority"] == "高" else "中", "SKU": task["sku"], "主要问题": task["issue"],
        "信号数": len(task["codes"]), "数据事实": task["fact"], "建议核查": task["check"],
    } for task in tasks[:10]], index=range(1, min(10, len(tasks)) + 1)))
    if len(tasks) > 10:
        st.caption("页面展示前 10 项，完整清单可在 Excel 的 Summary 工作表中查看。")


def _render_validation(result: PipelineResult) -> None:
    report = result.validation.report
    st.subheader(ui.TEXT['validation'])
    row_columns = st.columns(4)
    for column, label, value in zip(
        row_columns,
        (ui.TEXT['raw_rows'], ui.TEXT['valid_rows'], ui.TEXT['excluded_rows'], ui.TEXT['warning_rows']),
        (
            report.total_rows,
            report.valid_rows,
            report.excluded_rows,
            report.warning_rows,
        ),
    ):
        column.metric(label, value)

    issue_columns = st.columns(3)
    issue_columns[0].metric(ui.TEXT['fatal_issues'], len(report.fatal_errors))
    issue_columns[1].metric(ui.TEXT['error_issues'], len(report.errors))
    issue_columns[2].metric(ui.TEXT['warning_issues'], len(report.warnings))

    if report.fatal_errors:
        st.error(
            ui.TEXT['validation_failed']
        )
    else:
        st.caption(ui.TEXT["verified_usd" if "currency" in result.validation.clean_data else "assumed_usd"])
        if result.status is PipelineStatus.NO_VALID_ROWS:
            st.warning(ui.TEXT["no_valid_rows"])
        if report.errors:
            st.error(
                ui.TEXT["validation_errors"].format(count=len(report.errors))
            )
        if report.warnings:
            st.warning(
                ui.TEXT["validation_warnings"].format(count=len(report.warnings))
            )
        if result.status is PipelineStatus.SUCCESS and not report.errors and not report.warnings:
            st.success(ui.TEXT['validation_clean'])

    issues = validation_issues_dataframe(result.validation)
    if not issues.empty:
        _render_table(
            issues, "validation",
            height=min(420, 38 * (len(issues) + 1)),
        )


def _render_metrics(result: PipelineResult, group_label: str) -> None:
    if result.status is not PipelineStatus.SUCCESS or result.metrics is None:
        return
    st.subheader(ui.TEXT['metrics'])
    st.caption(ui.TEXT["metric_groups"].format(
        count=len(result.metrics), scope=ui.GROUP_LABELS[group_label]
    ))
    if result.metrics.empty:
        st.info(ui.TEXT['no_metrics'])
        return
    st.caption(ui.TEXT["metric_scope"])
    if "date" in result.metrics:
        st.caption(ui.TEXT["daily_stock_scope"])
    else:
        st.caption(ui.TEXT["stock_scope"].format(latest=result.validation.clean_data["date"].max()))
    _render_table(
        build_metrics_display(result.metrics, result.overview.thresholds), "metrics",
        height=min(520, 38 * (len(result.metrics) + 1)),
    )


def _render_diagnostics(result: PipelineResult) -> None:
    if result.status is not PipelineStatus.SUCCESS or result.diagnostics is None:
        return
    st.subheader(ui.TEXT['diagnostics'])
    st.caption(ui.TEXT["diagnostics_help"])
    t = result.overview.thresholds
    st.caption(f"CTR < {t.ctr:.2%} · CVR < {t.cvr:.2%} · MER < {t.roas:.2f}x · 广告 ROAS < {t.ad_roas:.2f}x · 期间退款订单比 > {t.refund_rate:.2%}")
    if result.diagnostics.empty:
        st.info(
            ui.TEXT['no_diagnostics']
        )
        return
    _render_table(
        build_diagnostics_display(result.diagnostics, result.overview.thresholds), "diagnostics",
        height=min(520, 44 * (len(result.diagnostics) + 1)),
    )


def _clear_report() -> None:
    st.session_state.excel_bytes = None
    st.session_state.report_error = None


def _render_download(result: PipelineResult) -> None:
    st.subheader(ui.TEXT['excel'])
    language = st.radio("报表格式", ["中文报表", "原始字段版"], horizontal=True,
                        key="report_language", on_change=_clear_report)
    chinese = language == "中文报表"
    st.caption("中文报表适合阅读和复盘。原始字段版保留英文表名、字段和 JSON 判断依据，便于程序处理。")
    action = st.empty()
    if st.session_state.excel_bytes is None and action.button(
        ui.TEXT["prepare_excel"], key="prepare_excel_report",
    ):
        with st.spinner(ui.TEXT["preparing_excel"]):
            artifacts = _prepare_report(result, chinese=chinese)
        st.session_state.excel_bytes = artifacts.excel_bytes
        st.session_state.report_error = artifacts.report_error
    if st.session_state.report_error is not None:
        _render_error(st.session_state.report_error)
    if st.session_state.excel_bytes is None:
        return
    action.download_button(
        ui.TEXT['download_excel'],
        data=st.session_state.excel_bytes,
        file_name=(st.session_state.download_filename.removesuffix(DOWNLOAD_FILENAME_SUFFIX) + "_经营报告.xlsx"
                   if chinese else st.session_state.download_filename),
        mime=DOWNLOAD_MIME,
        key="download_excel_report",
        type="primary",
        on_click="ignore",
    )


_LIMIT_LABELS = {
    "ctr": "最低点击率 CTR（%）", "cvr": "最低转化率 CVR（%）",
    "roas": "最低综合投产比 MER（倍）", "ad_roas": "最低广告 ROAS（倍）",
    "refund_rate": "最高期间退款订单比（%）",
}


def _reset_limits() -> None:
    for name in _LIMIT_LABELS:
        st.session_state.pop(f"limit_{name}", None)


def _threshold_controls() -> Thresholds:
    values = {}
    with st.expander("诊断阈值"):
        st.caption("低于下限或高于上限才提示。只影响本次会话，最低样本量保持不变。")
        for name, label in _LIMIT_LABELS.items():
            scale = 100 if name in PERCENTAGE_COLUMNS else 1
            value = st.number_input(
                label, min_value=0.0, max_value=100.0 if name == "ctr" else None,
                value=getattr(DEFAULT_THRESHOLDS, name) * scale,
                step=0.1, format="%.2f", key=f"limit_{name}",
            )
            values[name] = float(Decimal(str(round(value, 2))) / scale)
        st.button("恢复默认阈值", on_click=_reset_limits, width="stretch")
    return Thresholds(**values)


def _select_worksheet(content: bytes, filename: str) -> str | None:
    # Retain names in this upload's session, never a workbook or a cross-user cache.
    upload = build_analysis_signature(content, filename, None)
    if st.session_state.get("workbook_id") != upload:
        names = excel_sheet_names(content)
        st.session_state.workbook_id = upload
        st.session_state.worksheet_names = names
        st.session_state.pop("worksheet", None)
    names = st.session_state.worksheet_names
    if len(names) == 1:
        st.text(f"本次读取的工作表 · {names[0]}")
        return names[0]
    return st.selectbox(
        f"工作表（共 {len(names)} 张含数据的表，仅分析所选表）",
        names, index=None, placeholder="请选择工作表", key="worksheet",
    )


def main() -> None:
    """Render the single-page Streamlit application."""

    st.set_page_config(
        page_title=APP_TITLE,
        page_icon=":material/radar:",
        layout="wide",
    )
    st.html(f"<style>{_APP_STYLES}</style>")
    _initialize_session_state()
    st.title(APP_TITLE)
    st.caption(APP_SUBTITLE)
    with st.sidebar:
        st.subheader(ui.TEXT["upload_section"])
        upload = st.file_uploader(
            ui.TEXT["upload"], type=["csv", "xlsx"], help=ui.TEXT["upload_help"],
            key="operations_data_upload",
        )
        if upload is not None:
            st.session_state.demo = False
        elif st.session_state.get("demo"):
            if st.button("退出演示", key="exit_demo", width="stretch"):
                st.session_state.demo = False
                st.rerun()
        elif st.button("体验 28 天演示", key="use_demo", width="stretch"):
            st.session_state.demo = True
            st.rerun()

        is_demo = st.session_state.get("demo", False)
        filename = upload.name if upload is not None else None
        file_bytes = upload.getvalue() if upload is not None else None
        if is_demo:
            filename, file_bytes = _DEMO_FILE.name, _DEMO_FILE.read_bytes()
        sheet_name = None
        sheet_error = None
        needs_selection = False
        if filename and filename.lower().endswith(".xlsx"):
            try:
                sheet_name = _select_worksheet(file_bytes, filename)
                needs_selection = sheet_name is None
            except DataLoadError as error:
                sheet_error = error_presentation(error)
        group_label = st.selectbox(
            ui.TEXT["analysis_level"], options=tuple(GROUP_BY_OPTIONS),
            format_func=ui.GROUP_LABELS.__getitem__, key="analysis_level",
            index=tuple(GROUP_BY_OPTIONS).index(DEFAULT_GROUP_BY_LABEL),
        )
        group_by = resolve_group_by(group_label)
        thresholds = _threshold_controls()
        current_signature = (
            build_analysis_signature(file_bytes, filename, group_by, sheet_name, thresholds)
            if file_bytes is not None else None
        )
        _sync_analysis_signature(current_signature)
        run_clicked = st.button(
            ui.TEXT["run"], type="primary", width="stretch",
            disabled=file_bytes is None or needs_selection or sheet_error is not None,
            key="run_analysis",
        )
        st.caption("文件在本机分析。仅在主动生成 AI 洞察时发送经营汇总和诊断明细。")
    if sheet_error is not None:
        _render_error(sheet_error)
        return
    if needs_selection:
        st.info(ui.ERROR_MESSAGES["SHEET_SELECTION_REQUIRED"])
        return
    if (run_clicked or (is_demo and not st.session_state.analysis_signature)) and file_bytes is not None:
        _clear_analysis_state()
        st.session_state.analysis_signature = current_signature
        with st.spinner(ui.TEXT['analyzing']):
            try:
                result = run_pipeline(
                    file_bytes,
                    filename=filename,
                    group_by=group_by,
                    sheet_name=sheet_name,
                    thresholds=thresholds,
                )
                st.session_state.pipeline_result = result
                st.session_state.download_filename = build_download_filename(filename)
                if result.status is not PipelineStatus.SUCCESS:
                    _clear_ai_state()
            except (
                DataLoadError,
                PipelineError,
                MetricsCalculationError,
                DiagnosticsError,
            ) as error:
                st.session_state.analysis_error = error_presentation(error)
            except Exception as error:
                logger.exception("Unexpected application error during analysis")
                st.session_state.analysis_error = error_presentation(error)

    if file_bytes is None:
        st.info(ui.TEXT['no_upload'])
        st.subheader("先用演示数据试一次")
        st.write("选择侧栏的「体验 28 天演示」，查看商品断货、广告转化和退款异常，再展开周环比对比最近两周。")
        st.download_button("下载 28 天示例表", _DEMO_FILE.read_bytes(), _DEMO_FILE.name,
                           mime=DOWNLOAD_MIME, key="download_demo", on_click="ignore")
        st.divider()
        st.subheader("准备自己的数据")
        st.write("每行填写一天内同一平台、国家和 SKU 的经营数据。金额请统一为美元。")
        st.code(",".join(REQUIRED_COLUMNS), language=None, wrap_lines=True)
        st.caption("可选列 currency 用于核对币种，ad_sales 用于计算广告归因 ROAS。")
        return

    analysis_error = st.session_state.analysis_error
    result = st.session_state.pipeline_result
    if analysis_error is not None:
        _render_error(analysis_error)
        return
    if result is None:
        st.info(ui.TEXT['ready'])
        return

    if result.overview is None:
        _render_validation(result)
        _render_download(result)
        return

    tabs = st.tabs(["经营概览", "数据校验", "运营指标", "诊断信号", "Excel 报表", "AI 洞察"])
    with tabs[0]:
        _render_overview(result)
    with tabs[1]:
        _render_validation(result)
    with tabs[2]:
        _render_metrics(result, group_label)
    with tabs[3]:
        _render_diagnostics(result)
    with tabs[4]:
        _render_download(result)
    with tabs[5]:
        _render_ai_section(result)


if __name__ == "__main__":
    main()
