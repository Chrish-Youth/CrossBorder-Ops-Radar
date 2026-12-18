"""Read CSV and XLSX uploads into raw pandas DataFrames."""

from __future__ import annotations

import csv
from io import BytesIO, StringIO
from pathlib import Path
from typing import IO, Any

import pandas as pd


class DataLoadError(Exception):
    """A stable, user-facing failure raised while reading an input file."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


FileSource = str | Path | bytes | bytearray | IO[Any]


def _read_source_bytes(source: FileSource) -> bytes:
    if isinstance(source, (str, Path)):
        try:
            return Path(source).read_bytes()
        except Exception as exc:
            raise DataLoadError(
                "FILE_READ_ERROR", f"无法读取文件：{exc}"
            ) from exc

    if isinstance(source, (bytes, bytearray)):
        return bytes(source)

    if not hasattr(source, "read"):
        raise DataLoadError("FILE_READ_ERROR", "输入对象不是可读取的文件。")

    try:
        if hasattr(source, "seek"):
            source.seek(0)
        content = source.read()
    except DataLoadError:
        raise
    except Exception as exc:
        raise DataLoadError(
            "FILE_READ_ERROR", f"读取上传文件时发生错误：{exc}"
        ) from exc

    if isinstance(content, str):
        return content.encode("utf-8")
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    raise DataLoadError("FILE_READ_ERROR", "上传文件返回了无法识别的内容类型。")


def _ensure_non_empty(content: bytes) -> None:
    if not content:
        raise DataLoadError("EMPTY_FILE", "文件为空，无法读取数据。")


def _decode_csv(content: bytes) -> str:
    last_encoding_error: UnicodeDecodeError | None = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError as exc:
            last_encoding_error = exc

    raise DataLoadError(
        "FILE_READ_ERROR", "CSV 编码无法识别，请使用 UTF-8-SIG 或 GB18030。"
    ) from last_encoding_error


def _validate_csv_structure(content: bytes) -> str:
    if b"\x00" in content:
        raise DataLoadError(
            "MALFORMED_CSV",
            "CSV 文件包含不受支持的 NUL byte。",
        )

    text = _decode_csv(content)
    try:
        reader = csv.reader(StringIO(text, newline=""), strict=True)
        header: list[str] | None = None
        data_row_count = 0
        for record in reader:
            if not record:
                continue
            if header is None:
                header = record
                continue

            data_row_count += 1
            if len(record) != len(header):
                raise DataLoadError(
                    "MALFORMED_CSV",
                    (
                        f"CSV 逻辑记录 {data_row_count + 1} 包含 {len(record)} 个字段，"
                        f"但表头包含 {len(header)} 个字段。"
                    ),
                )
    except csv.Error as exc:
        raise DataLoadError("MALFORMED_CSV", f"CSV 结构无法解析：{exc}") from exc

    if header is None or not any(header):
        raise DataLoadError("EMPTY_FILE", "CSV 文件不包含可读取的数据。")
    if data_row_count == 0:
        raise DataLoadError("EMPTY_FILE", "CSV 文件没有数据行。")
    return text


def _use_original_header(frame: pd.DataFrame) -> pd.DataFrame:
    """Keep duplicate names visible to validation instead of adding .1 suffixes."""
    headers = [
        f"Unnamed: {i}" if name == "" else name
        for i, name in enumerate(frame.iloc[0])
    ]
    data = frame.iloc[1:].reset_index(drop=True)
    data.columns = headers
    return data


def load_csv(source: FileSource) -> pd.DataFrame:
    """Load a CSV while preserving raw text for the validator."""

    content = _read_source_bytes(source)
    _ensure_non_empty(content)
    text = _validate_csv_structure(content)
    try:
        frame = pd.read_csv(
            StringIO(text),
            header=None,
            dtype=str,
            keep_default_na=False,
        )
        return _use_original_header(frame)
    except Exception as exc:
        raise DataLoadError(
            "FILE_READ_ERROR", f"CSV 文件无法解析：{exc}"
        ) from exc


def _data_sheets(workbook: pd.ExcelFile) -> list[str]:
    """Inspect only enough rows to find a header and one data record."""
    names = []
    for sheet in workbook.book.worksheets:
        filled = 0
        for row in sheet.iter_rows(values_only=True):
            if any(value is not None and str(value).strip() for value in row):
                filled += 1
                if filled == 2:
                    names.append(sheet.title)
                    break
    if not names:
        raise DataLoadError("EMPTY_FILE", "XLSX 文件中没有可读取的数据行。")
    return names


def excel_sheet_names(source: FileSource) -> list[str]:
    content = _read_source_bytes(source)
    _ensure_non_empty(content)
    try:
        with pd.ExcelFile(BytesIO(content), engine="openpyxl") as workbook:
            return _data_sheets(workbook)
    except DataLoadError:
        raise
    except Exception as exc:
        raise DataLoadError("FILE_READ_ERROR", "无法读取 XLSX 工作表。") from exc


def load_excel(source: FileSource, *, sheet_name: str | None = None) -> pd.DataFrame:
    """Read exactly one worksheet. Require a choice for ambiguous workbooks."""

    try:
        content = _read_source_bytes(source)
        _ensure_non_empty(content)
        with pd.ExcelFile(BytesIO(content), engine="openpyxl") as workbook:
            if sheet_name is None:
                names = _data_sheets(workbook)
                if len(names) > 1:
                    raise DataLoadError("SHEET_SELECTION_REQUIRED", "存在多张数据表，请选择一张。")
                sheet_name = names[0]
            if sheet_name not in workbook.sheet_names:
                raise DataLoadError("INVALID_SHEET", "所选工作表不存在。")
            dataframe = pd.read_excel(
                workbook, sheet_name=sheet_name, header=None, dtype=object, keep_default_na=False,
            )
            if len(dataframe) > 1:
                data = _use_original_header(dataframe)
                data.attrs["source_sheet"] = sheet_name
                return data
    except DataLoadError:
        raise
    except Exception as exc:
        raise DataLoadError(
            "FILE_READ_ERROR", f"XLSX 文件无法解析：{exc}"
        ) from exc

    raise DataLoadError("EMPTY_FILE", "XLSX 文件中没有可读取的数据行。")


def load_file(
    source: FileSource, filename: str | None = None, *, sheet_name: str | None = None,
) -> pd.DataFrame:
    """Dispatch a file to the appropriate loader based on its extension."""

    resolved_name = filename
    if resolved_name is None:
        if isinstance(source, (str, Path)):
            resolved_name = str(source)
        else:
            resolved_name = getattr(source, "name", None)

    suffix = Path(resolved_name).suffix.lower() if resolved_name else ""
    if suffix == ".csv":
        if sheet_name is not None:
            raise DataLoadError("INVALID_SHEET", "CSV 文件没有工作表。")
        return load_csv(source)
    if suffix == ".xlsx":
        return load_excel(source, sheet_name=sheet_name)

    displayed_type = suffix or "无扩展名"
    raise DataLoadError(
        "UNSUPPORTED_FILE_TYPE",
        f"不支持的文件类型：{displayed_type}。V1 仅支持 .csv 和 .xlsx。",
    )
