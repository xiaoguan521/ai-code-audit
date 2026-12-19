"""零依赖 OOXML (.xlsx) 导出器，供代码检查记录台账直接导出原生 Excel 文件。"""
from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from xml.sax.saxutils import escape


def _col_letter(idx: int) -> str:
    """1-based 列号转 Excel 列字母（1 -> A, 27 -> AA）。"""
    out = []
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _sanitize_xml_text(val: object) -> str:
    """过滤 XML 1.0 不允许的控制字符（保留 \t \n \r），防止 Excel 报文件修复提示。"""
    s = str(val if val is not None else "")
    cleaned = "".join(
        ch for ch in s
        if ch in ("\t", "\n", "\r") or (0x20 <= ord(ch) <= 0xD7FF) or (0xE000 <= ord(ch) <= 0xFFFD)
    )
    return escape(cleaned)


def build_xlsx_bytes(
    headers: list[str],
    rows: list[list[object]],
    *,
    sheet_name: str = "代码检查记录台账",
    col_widths: list[float] | None = None,
) -> bytes:
    """将表头与二维数据生成带样式、冻结首行、筛选与合适列宽的标准 .xlsx 字节流。"""
    safe_sheet = (sheet_name or "Sheet1").replace("/", "_").replace("\\", "_").replace(":", "_")[:31]
    ncols = max(1, len(headers))
    nrows = len(rows) + 1
    last_col = _col_letter(ncols)

    # 样式：s=0 默认正文（自动换行、顶部对齐），s=1 表头（蓝底白字加粗居中），s=2 居中短列
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="2">
    <font><sz val="10"/><name val="Microsoft YaHei"/></font>
    <font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Microsoft YaHei"/></font>
  </fonts>
  <fills count="3">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1D4ED8"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFD1D5DB"/></left>
      <right style="thin"><color rgb="FFD1D5DB"/></right>
      <top style="thin"><color rgb="FFD1D5DB"/></top>
      <bottom style="thin"><color rgb="FFD1D5DB"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="3">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">
      <alignment vertical="center" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="center" vertical="center" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">
      <alignment horizontal="center" vertical="center" wrapText="1"/>
    </xf>
  </cellXfs>
</styleSheet>"""

    cols_xml_parts: list[str] = []
    if col_widths:
        cols_xml_parts.append("<cols>")
        for idx, width in enumerate(col_widths, 1):
            cols_xml_parts.append(f'<col min="{idx}" max="{idx}" width="{width:.1f}" customWidth="1"/>')
        cols_xml_parts.append("</cols>")
    cols_xml = "".join(cols_xml_parts)

    sheet_rows: list[str] = []
    # Header row
    h_cells = []
    for c_idx, h in enumerate(headers, 1):
        ref = f"{_col_letter(c_idx)}1"
        h_cells.append(f'<c r="{ref}" t="inlineStr" s="1"><is><t>{_sanitize_xml_text(h)}</t></is></c>')
    sheet_rows.append(f'<row r="1" ht="24" customHeight="1">{"".join(h_cells)}</row>')

    # Data rows
    center_headers = {"序号", "台账ID", "分支", "问题等级", "是否需整改", "整改计划完成时间", "是否整改完成", "整改实际完成时间"}
    center_cols = {idx for idx, h in enumerate(headers, 1) if str(h).strip() in center_headers}
    for r_idx, row in enumerate(rows, 2):
        cells_xml = []
        for c_idx in range(1, ncols + 1):
            val = row[c_idx - 1] if c_idx - 1 < len(row) else ""
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cells_xml.append(f'<c r="{ref}" s="2"><v>{val}</v></c>')
            else:
                style_id = "2" if c_idx in center_cols else "0"
                cells_xml.append(
                    f'<c r="{ref}" t="inlineStr" s="{style_id}"><is><t>{_sanitize_xml_text(val)}</t></is></c>'
                )
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '</sheetView></sheetViews>'
        '<sheetFormatPr defaultRowHeight="20"/>'
        f"{cols_xml}"
        f'<sheetData>{"".join(sheet_rows)}</sheetData>'
        f'<autoFilter ref="A1:{last_col}{nrows}"/>'
        "</worksheet>"
    )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{escape(safe_sheet)}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )

    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    )

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


_CELL_COL_RE = re.compile(r"^([A-Za-z]+)")


def _col_index(col_ref: str) -> int:
    """Excel 列字母转 0-based 索引（A -> 0, AA -> 26）。"""
    m = _CELL_COL_RE.match(col_ref or "")
    if not m:
        return -1
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def parse_xlsx_bytes(data: bytes) -> tuple[list[str], list[list[str]]]:
    """零依赖解析标准 .xlsx 首个工作表，返回 (headers, rows)（自动处理 sharedStrings、inlineStr 与空单元格偏移）。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("不是有效的 .xlsx 文件（ZIP 结构损坏）") from exc

    with zf:
        names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot:
                if si.tag.endswith("}si") or si.tag == "si":
                    shared_strings.append(
                        "".join(t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t")
                    )

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in names:
            cands = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not cands:
                raise ValueError("Excel 文件中未找到任何工作表")
            sheet_name = cands[0]

        root = ET.fromstring(zf.read(sheet_name))
        all_rows: list[list[str]] = []
        for row_el in root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            row_vals: list[str] = []
            for cell in row_el:
                if not (cell.tag.endswith("}c") or cell.tag == "c"):
                    continue
                ref = cell.attrib.get("r", "")
                c_idx = _col_index(ref)
                if c_idx < 0:
                    c_idx = len(row_vals)
                while len(row_vals) <= c_idx:
                    row_vals.append("")
                ctype = cell.attrib.get("t", "")
                v_el = next((ch for ch in cell if ch.tag.endswith("}v") or ch.tag == "v"), None)
                is_el = next((ch for ch in cell if ch.tag.endswith("}is") or ch.tag == "is"), None)
                val = ""
                if ctype == "s" and v_el is not None and v_el.text is not None:
                    try:
                        val = shared_strings[int(v_el.text)]
                    except (ValueError, IndexError):
                        val = v_el.text
                elif ctype == "inlineStr" or is_el is not None:
                    src = is_el if is_el is not None else cell
                    val = "".join(x.text or "" for x in src.iter() if x.tag.endswith("}t") or x.tag == "t")
                elif v_el is not None and v_el.text is not None:
                    val = v_el.text
                row_vals[c_idx] = val.strip()
            if any(v for v in row_vals):
                all_rows.append(row_vals)

    if not all_rows:
        return [], []
    headers = [h.strip() for h in all_rows[0]]
    width = len(headers)
    data_rows: list[list[str]] = []
    for r in all_rows[1:]:
        if len(r) < width:
            r = r + [""] * (width - len(r))
        data_rows.append(r[:width])
    return headers, data_rows
