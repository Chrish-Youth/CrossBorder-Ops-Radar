"""User-visible AI behavior through the Streamlit entry point, with offline responses."""

import json
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from src import deepseek_provider, ui_text as ui
from src.config import REQUIRED_COLUMNS
from src.insight_prompt import MAX_PROMPT_BYTES
from src.insight_provider import (
    PROVIDER_TIMEOUT,
    InsightProviderError,
    MockInsightProvider,
    ProviderUsage,
)
from src.pipeline import PipelineStatus

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "data/sample_ecommerce_data.csv"
SUMMARY = "销售额 USD 6,368.22，广告花费 USD 1,675.00"


def response(summary="错误摘要，销售额为 999 万元。"):
    return json.dumps({
        "version": "2",
        "executive_summary": summary,
        "priority_insights": [],
        "overall_limitations": ["归因还需要更多数据。"],
    }, ensure_ascii=False)


@pytest.fixture
def provider(monkeypatch):
    fake = MockInsightProvider(response(), usage=ProviderUsage(100, 20, 120))
    monkeypatch.setattr(deepseek_provider, "DeepSeekInsightProvider", lambda: fake)
    return fake


def analyze(path=SAMPLE):
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=20).run()
    mime = "text/csv" if path.suffix == ".csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    at.file_uploader("operations_data_upload").upload(path.name, path.read_bytes(), mime).run()
    at.button("run_analysis").click().run()
    assert not at.exception
    return at


def generate(at):
    at.button("generate_ai_insights").click().run()
    assert not at.exception


def visible_text(at):
    elements = (*at.error, *at.warning, *at.info, *at.markdown, *at.caption, *at.text)
    return "\n".join(str(element.value) for element in elements)


def test_without_key_analysis_and_download_work_before_and_after_ai_click(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    at = analyze(ROOT / "data/demo/interview_success.xlsx")
    at.button("prepare_excel_report").click().run()
    workbook = at.session_state["excel_bytes"]
    assert workbook and not at.error
    assert "DEEPSEEK_API_KEY" not in visible_text(at)

    generate(at)
    assert "DEEPSEEK_API_KEY" in at.error[0].value
    assert at.session_state["excel_bytes"] == workbook
    assert at.download_button("download_excel_report").label == ui.TEXT["download_excel"]


def test_generate_once_and_passive_reruns_keep_the_result(provider):
    at = analyze()
    assert provider.call_count == 0
    generate(at)
    assert provider.call_count == 1
    assert at.button("generate_ai_insights").label == ui.TEXT["regenerate"]
    assert SUMMARY in visible_text(at)
    assert "错误摘要" not in repr(at.session_state.filtered_state)
    assert "合计 120 Token" in visible_text(at)

    at.run()
    at.button("run_analysis").click().run()
    assert provider.call_count == 1
    assert SUMMARY in visible_text(at)
    at.button("prepare_excel_report").click().run()
    assert provider.call_count == 1
    assert SUMMARY in visible_text(at)
    assert len(at.download_button) == 1


def test_large_upload_sends_bounded_detail_once_and_preserves_coverage_on_failure(
    provider, tmp_path,
):
    source = tmp_path / "large.csv"
    lines = [",".join(REQUIRED_COLUMNS)]
    for i in range(80):
        lines.append(f"2026-01-01,Amazon,US,SKU-{i:04d},Product,2000,100,0,0,0,50,0,20")
    source.write_text("\n".join(lines), encoding="utf-8")
    at = analyze(source)
    generate(at)
    assert provider.call_count == 1
    prompt = provider.last_prompt
    assert len((prompt.system_prompt + prompt.user_prompt).encode()) <= MAX_PROMPT_BYTES
    coverage = at.session_state["ai_coverage"]
    assert "/80 个分组" in coverage and "/320 条诊断信号" in coverage
    assert coverage in visible_text(at)
    assert len(at.session_state["pipeline_result"].diagnostics) == 320
    provider.error = InsightProviderError(PROVIDER_TIMEOUT, "SENSITIVE")
    generate(at)
    assert coverage in visible_text(at)
    assert "80 个 SKU 中有 80 个触发" in visible_text(at)
    at.selectbox("analysis_level").select("Overall").run()
    assert at.session_state["ai_coverage"] is None


def test_timeout_requires_manual_retry_and_usage_is_optional(provider):
    at = analyze(ROOT / "data/demo/interview_success.xlsx")
    provider.error = InsightProviderError(PROVIDER_TIMEOUT, "SENSITIVE")
    generate(at)
    assert provider.call_count == 1
    assert ui.AI_ERROR_MESSAGES[PROVIDER_TIMEOUT] in at.error[0].value
    assert "SENSITIVE" not in visible_text(at)
    assert at.session_state["ai_generation"] is None
    at.run()
    assert provider.call_count == 1

    provider.error = None
    provider.usage = None
    generate(at)
    assert provider.call_count == 2 and not at.error
    assert "销售额 USD 35,592.98" in visible_text(at)
    assert "DeepSeek 报告的用量" not in visible_text(at)


def test_evidence_and_suggested_checks_are_shown_for_the_matching_sku(provider):
    payload = json.loads(response())
    payload["priority_insights"] = [{
        "scope": {"sku": "SKU-LOW-CVR"},
        "observation": "转化率为 95%，已确认是定价问题。",
        "evidence_codes": ["LOW_CVR", "LOW_ROAS"],
        "possible_explanations": ["可能与归因差异有关。", "已确认是定价问题。", "可能下降了 90%。"],
        "recommended_checks": ["核查落地页一致性。", "核查销售额大涨 80% 的原因。"],
        "confidence": "medium",
    }]
    provider.response = json.dumps(payload, ensure_ascii=False)
    at = analyze()
    generate(at)
    for expected in ("250 次点击，CVR 0.80%", "LOW_CVR", "核查落地页一致性。", "置信度：中", "可能与归因差异有关。"):
        assert expected in visible_text(at)
    for unsupported in ("95%", "已确认是定价问题", "90%", "大涨 80%"):
        assert unsupported not in visible_text(at)


@pytest.mark.parametrize("prior_success", [False, True])
def test_invalid_language_does_not_publish_response_or_overwrite_success(provider, caplog, prior_success):
    at = analyze()
    if prior_success:
        generate(at)
    previous = at.session_state["ai_generation"]
    secret = "SECRET_ENGLISH_PROVIDER_OUTPUT_123"
    provider.response = response(secret)
    generate(at)

    assert provider.call_count == (2 if prior_success else 1)
    assert at.session_state["ai_generation"] == previous
    assert ui.AI_REJECTION_MESSAGE in visible_text(at)
    assert (SUMMARY in visible_text(at)) == prior_success
    assert secret not in visible_text(at)
    assert secret not in repr(at.session_state.filtered_state)
    assert secret not in caplog.text

    provider.response = response("重新生成的摘要。")
    generate(at)
    assert SUMMARY in visible_text(at)
    assert "重新生成的摘要。" not in visible_text(at)
    assert ui.AI_REJECTION_MESSAGE not in visible_text(at)


@pytest.mark.parametrize("change", ["filename", "bytes", "group", "remove"])
def test_change_of_analysis_clears_ai_result_and_error(provider, change):
    at = analyze()
    generate(at)
    provider.error = InsightProviderError(PROVIDER_TIMEOUT, "SENSITIVE")
    generate(at)
    if change == "group":
        at.selectbox("analysis_level").select("Overall").run()
    elif change == "remove":
        at.file_uploader("operations_data_upload").clear().run()
    else:
        filename = "renamed.csv" if change == "filename" else SAMPLE.name
        content = SAMPLE.read_bytes() if change == "filename" else b"sku\nchanged\n"
        at.file_uploader("operations_data_upload").upload(filename, content, "text/csv").run()

    assert not at.exception
    assert provider.call_count == 2
    assert at.session_state["ai_generation"] is None
    assert at.session_state["ai_error"] is None
    assert SUMMARY not in visible_text(at)


def test_fatal_input_has_no_ai_action(provider):
    at = analyze(ROOT / "data/demo/interview_fatal_missing_country.xlsx")
    assert at.session_state["pipeline_result"].status is PipelineStatus.VALIDATION_FAILED
    assert ui.TEXT["generate"] not in [button.label for button in at.button]
    assert provider.call_count == 0
