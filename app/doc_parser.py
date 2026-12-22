"""企业多格式知识库文档解析器（支持 Markdown / TXT / PDF / Excel .xlsx）。

设计目的：
- 解决福建企业现场常见痛点：公司政策、商品规格和售后标准大多散落在 PDF 制度文件和 Excel 表格里，而非干净的 Markdown；
- PDF 按页提取并保留 `第 N 页` 章节定位，Excel 按 Sheet 与表头键值对结构化转换，确保 RAG 召回后仍可精确溯源至 `[文件名#Sheet/页码]`。
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import List, Tuple

from openpyxl import load_workbook
from pypdf import PdfReader

SUPPORTED_EXTENSIONS = {".md", ".txt", ".pdf", ".xlsx"}


def decode_text_bytes(raw_bytes: bytes) -> str:
    """文本编码自适应解码：优先 UTF-8（含 BOM），失败时回退 GB18030。

    中文 Windows 记事本 / 老 OA 导出的 TXT 常为 GBK，若一律按 UTF-8 + ignore 解码会静默丢字变成乱码。
    """
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def extract_sections_from_bytes(filename: str, raw_bytes: bytes) -> List[Tuple[str, str]]:
    """根据扩展名解析文档，返回 [(section_name, content_text), ...] 列表。"""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"不支持的文件格式 {ext}，当前支持：{', '.join(sorted(SUPPORTED_EXTENSIONS))}")

    if ext in (".md", ".txt"):
        text = decode_text_bytes(raw_bytes)
        return _parse_markdown_sections(filename, text)
    if ext == ".pdf":
        return _parse_pdf_sections(raw_bytes)
    if ext == ".xlsx":
        return _parse_xlsx_sections(raw_bytes)
    return []


def extract_sections_from_file(path: Path) -> List[Tuple[str, str]]:
    return extract_sections_from_bytes(path.name, path.read_bytes())


def _parse_markdown_sections(doc_name: str, text: str) -> List[Tuple[str, str]]:
    lines = text.splitlines()
    cur_section = "总览"
    buf: List[str] = []
    sections: List[Tuple[str, str]] = []

    def flush() -> None:
        body = "\n".join(buf).strip()
        if not body:
            return
        if len(body) <= 650:
            sections.append((cur_section, body))
        else:
            paras = [p.strip() for p in re.split(r"\n{1,2}", body) if p.strip()]
            cur = ""
            idx = 1
            for p in paras:
                if len(cur) + len(p) > 550 and cur:
                    sections.append((f"{cur_section}({idx})", cur.strip()))
                    cur = p
                    idx += 1
                else:
                    cur = f"{cur}\n{p}".strip()
            if cur:
                sections.append((f"{cur_section}({idx})" if idx > 1 else cur_section, cur.strip()))

    for ln in lines:
        if ln.startswith("# "):
            continue
        elif ln.startswith("## "):
            flush()
            buf = []
            cur_section = ln[3:].strip()
        else:
            buf.append(ln)
    flush()
    return sections


def _parse_pdf_sections(raw_bytes: bytes) -> List[Tuple[str, str]]:
    reader = PdfReader(io.BytesIO(raw_bytes))
    sections: List[Tuple[str, str]] = []
    for page_idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        if not txt:
            continue
        # 清理多余空白换行，保留段落边界
        cleaned = re.sub(r"[ \t]+", " ", txt)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        if len(cleaned) <= 700:
            sections.append((f"第{page_idx}页", cleaned))
        else:
            # 单页超长时按 550 字带 80 字重叠切分
            step = 470
            part_no = 1
            for start in range(0, len(cleaned), step):
                chunk = cleaned[start : start + 550].strip()
                if chunk:
                    sections.append((f"第{page_idx}页({part_no})", chunk))
                    part_no += 1
    return sections


def _parse_xlsx_sections(raw_bytes: bytes) -> List[Tuple[str, str]]:
    wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    sections: List[Tuple[str, str]] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows = list(ws.iter_rows(values_only=True))
            non_empty = [r for r in rows if any(c is not None and str(c).strip() for c in r)]
            if not non_empty:
                continue
            headers = [str(c).strip() if c is not None else f"列{i + 1}" for i, c in enumerate(non_empty[0])]
            data_rows = non_empty[1:] if len(non_empty) > 1 else []
            if not data_rows:
                sections.append((f"Sheet:{sheet_name}", " | ".join(headers)))
                continue

            # 每 10 行组成一个保留表头语义的结构化块，便于 RAG 精确命中某条 SKU 或政策行
            group_size = 10
            for g_idx, start in enumerate(range(0, len(data_rows), group_size), start=1):
                batch = data_rows[start : start + group_size]
                lines: List[str] = []
                for row in batch:
                    pairs = []
                    for h, val in zip(headers, row):
                        if val is not None and str(val).strip():
                            pairs.append(f"{h}: {str(val).strip()}")
                    if pairs:
                        lines.append("- " + "；".join(pairs))
                if lines:
                    sec = f"Sheet:{sheet_name}" if len(data_rows) <= group_size else f"Sheet:{sheet_name}(行{start + 1}-{start + len(batch)})"
                    sections.append((sec, "\n".join(lines)))
    finally:
        wb.close()
    return sections
