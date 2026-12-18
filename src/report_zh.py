"""Chinese labels and presentation for the four exported tables."""

from __future__ import annotations

import json
from math import ceil
from unicodedata import east_asian_width

from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from src import ui_text as ui

TITLES = ("经营概览", "校验明细", "运营指标", "诊断明细")
_SECTIONS = {
    "Pipeline": "分析结果", "Analysis": "分析范围", "Overall": "整体经营指标",
    "SKU priorities": "优先处理事项", "Validation": "数据质量", "Metrics": "指标统计",
    "Diagnostics": "诊断统计", "Scope": "统计口径", "Validation Code Counts": "校验问题统计",
    "Diagnostic Code Counts": "诊断信号统计", "Weekly comparison": "周环比",
    "Previous 7 days": "前 7 天", "Latest 7 days": "最近 7 天",
    "Change (%)": "相对变化", "Change (pp)": "百分点变化", "Thresholds": "诊断阈值",
}
_LABELS = {
    **ui.FIELD_LABELS,
    "Section": "类别", "Item": "项目", "Value": "数值或说明",
    "Status": "状态", "Worksheet": "来源工作表", "Detail grain": "明细维度",
    "start": "起始日期", "end": "结束日期", "calendar_days": "周期天数",
    "observed_days": "有效天数", "day_coverage": "日期覆盖率", "valid_row_rate": "有效行占比",
    "sku_count": "商品数（SKU）", "affected_skus": "异常商品数（SKU）",
    "sku_signals": "全周期 SKU 诊断信号数", "priority_count": "归并后处理事项数",
    "previous": "前 7 天", "current": "最近 7 天", "Currency": "币种",
    "Raw Rows": "原始行数", "Valid Rows": "有效行数", "Excluded Rows": "排除行数",
    "Warning Rows": "警告行数", "Fatal Issues": "致命问题数", "Error Issues": "错误问题数",
    "Warning Issues": "警告问题数", "Metrics Groups": "指标分组数", "Diagnostic Issues": "当前维度信号数",
    "snapshot_date": "快照日期", "cvr / aov / cpa": "转化率、客单价与广告成本",
}
_STATUS = {"SUCCESS": "分析完成", "NO_VALID_ROWS": "没有有效数据", "VALIDATION_FAILED": "文件校验失败"}
_HEADER = PatternFill("solid", fgColor="105C54")
_BAND = PatternFill("solid", fgColor="EFF6F5")
_ALERT = PatternFill("solid", fgColor="FFF1E6")
_WRAP = Alignment(wrap_text=True, vertical="center")


def _width(text: str) -> int:
    return sum(2 if east_asian_width(c) in "WFA" else 1 for c in text)


def _summary(row) -> None:
    section, item, value = row
    code = item.value
    if code == "Status":
        value.value = _STATUS.get(value.value, value.value)
    elif code == "Detail grain":
        value.value = " + ".join(_LABELS.get(k, "整体") for k in value.value.split(" + "))
    elif code == "Currency":
        value.value = "美元（已核对币种列）" if value.value == "USD (validated)" else "美元（未提供币种列）"
    elif section.value == "Scope":
        value.value = value.value.replace("Diagnostics 的 evidence", "诊断明细的判断依据")
    elif section.value == "Change (pp)":
        value.number_format = '0.00" 个百分点"'
    if section.value == "SKU priorities":
        facts, _, codes = value.value.rpartition("\n")
        value.value = facts + "\n" + "、".join(ui.DIAGNOSTIC_LABELS.get(k, k) for k in codes.split(", "))
    if section.value == "Validation Code Counts":
        item.value = ui.VALIDATION_MESSAGES.get(code, code).replace("{field}", "见校验明细")
    else:
        item.value = ui.DIAGNOSTIC_LABELS.get(code, _LABELS.get(code, code))
    section.value = _SECTIONS.get(section.value, section.value)


def localize_workbook(workbook, set_value) -> None:
    """Translate controlled labels only. Keep raw identifiers, date types and numeric cells."""
    for i, sheet in enumerate(workbook.worksheets):
        sheet.title = TITLES[i]
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.sheet_properties.tabColor = "10685C" if i == 0 else "54818B"
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        sheet.print_title_rows = "1:1"
        if sheet.max_column == 1 and sheet.max_row == 1:
            sheet["A1"] = "文件校验失败，未生成分析结果。请查看校验明细。"
            sheet.column_dimensions["A"].width = 68
            continue
        keys = [c.value for c in sheet[1]]
        widths = []
        for col, (cell, key) in enumerate(zip(sheet[1], keys), 1):
            cell.value = _LABELS.get(key, key)
            cell.fill = _HEADER
            cell.font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
            letter = get_column_letter(col)
            width = max(_width(cell.value) + 5, sheet.column_dimensions[letter].width, 13)
            if i == 0:
                width = (22, 36, 76)[col-1]
            elif key in ("message", "evidence"):
                width = 52
            elif key in ("metric", "field", "code"):
                width = 32
            widths.append(width)
            sheet.column_dimensions[letter].width = width
        sheet.row_dimensions[1].height = 29
        sheet.freeze_panes = "C2" if i == 0 else "B2"
        for n, row in enumerate(sheet.iter_rows(min_row=2), 2):
            if i == 0:
                _summary(row)
            if i in (1, 3):
                for key, cell in zip(keys, row):
                    if key in ("level", "severity"):
                        cell.value = ui.LEVEL_LABELS.get(cell.value, cell.value)
                    elif key in ("field", "metric") and cell.value in _LABELS:
                        cell.value = _LABELS[cell.value]
                    elif key == "evidence" and cell.value:
                        evidence = json.loads(cell.value)
                        if isinstance(evidence, dict):
                            set_value(cell, "  ·  ".join(
                                f"{ui.EVIDENCE_LABELS.get(k, _LABELS.get(k, k))} {v}" for k, v in evidence.items()
                            ))
            lines = 1
            highlight = i == 0 and row[0].value == "优先处理事项" and "[高]" in row[1].value
            for cell, width in zip(row, widths):
                if highlight or n % 2 == 0:
                    cell.fill = _ALERT if highlight else _BAND
                if isinstance(cell.value, str):
                    cell.alignment = _WRAP
                    lines = max(lines, sum(max(1, ceil(_width(part)/(width-4))) for part in cell.value.split("\n")))
            sheet.row_dimensions[n].height = min(400, 9 + 17 * lines)
