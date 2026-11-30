"""Zero-dependency pure-stdlib OpenXML (.xlsx/.xlsm) reader with XXE and zip-bomb guards."""
from __future__ import annotations

import datetime as dt
import io
from pathlib import Path
import re
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
import zipfile

from .store import SecurityBoundaryError

MAX_ENTRIES = 2000
MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024  # 256 MiB
RATIO_THRESHOLD_BYTES = 1_048_576  # 1 MiB
MAX_COMPRESSION_RATIO = 200

BUILTIN_DATE_FMT_IDS = frozenset(
    {14, 15, 16, 17, 18, 19, 20, 21, 22, 27, 30, 36, 45, 46, 47, 50, 57}
)

_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)\Z")
_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_QUOTED_RE = re.compile(r'"[^"]*"')
_ESCAPED_RE = re.compile(r"\\.")
_UNSAFE_XML_DECL_RE = re.compile(rb"<!(?:doctype|entity)\b", re.IGNORECASE)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _read_zip_entry_guarded(
    zf: zipfile.ZipFile, member_name: str, cumulative: list[int]
) -> bytes:
    info = zf.getinfo(member_name)
    if info.file_size > MAX_UNCOMPRESSED_BYTES:
        raise SecurityBoundaryError(
            f"Archive entry {member_name!r} exceeds maximum allowed uncompressed size."
        )
    if info.file_size > RATIO_THRESHOLD_BYTES:
        ratio = info.file_size / max(1, info.compress_size)
        if ratio > MAX_COMPRESSION_RATIO:
            raise SecurityBoundaryError(
                f"Archive entry {member_name!r} exceeds safe compression ratio ({ratio:.1f}x)."
            )

    buf = io.BytesIO()
    entry_bytes = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            entry_bytes += len(chunk)
            cumulative[0] += len(chunk)
            if cumulative[0] > MAX_UNCOMPRESSED_BYTES:
                raise SecurityBoundaryError(
                    "Archive exceeds cumulative 256 MiB uncompressed size limit."
                )
            if entry_bytes > RATIO_THRESHOLD_BYTES:
                ratio = entry_bytes / max(1, info.compress_size)
                if ratio > MAX_COMPRESSION_RATIO:
                    raise SecurityBoundaryError(
                        f"Archive entry {member_name!r} exceeds safe compression ratio ({ratio:.1f}x)."
                    )
            buf.write(chunk)

    raw = buf.getvalue()
    if member_name.lower().endswith((".xml", ".rels")) and _UNSAFE_XML_DECL_RE.search(raw):
        raise SecurityBoundaryError(
            f"Disallowed DOCTYPE/ENTITY declaration in XML entry {member_name!r}."
        )
    return raw


def _parse_col_index(ref: str) -> int:
    m = _CELL_REF_RE.match((ref or "").strip())
    if not m:
        return -1
    letters = m.group(1).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - 64)
    return idx - 1


def _is_date_format_code(code: str) -> bool:
    if not code:
        return False
    cleaned = _BRACKET_RE.sub("", code)
    cleaned = _QUOTED_RE.sub("", cleaned)
    cleaned = _ESCAPED_RE.sub("", cleaned)
    if any(ch in cleaned for ch in ("#", "0", "?")):
        return False
    low = cleaned.lower()
    return any(ch in low for ch in ("y", "d", "h", "s"))


def _excel_serial_to_datetime(serial: float, date1904: bool) -> dt.date | dt.datetime:
    if date1904:
        base = dt.datetime(1904, 1, 1)
        delta_days = serial
    else:
        if serial < 60:
            base = dt.datetime(1899, 12, 31)
        else:
            base = dt.datetime(1899, 12, 30)
        delta_days = serial
    val = base + dt.timedelta(days=delta_days)
    # Check if fractional day component is negligible
    frac = abs(serial - round(serial))
    if frac < 1e-9:
        return val.date()
    return val


def _parse_rels(raw: bytes) -> dict[str, str]:
    rels: dict[str, str] = {}
    root = ET.fromstring(raw)
    for elem in root:
        if _local_name(elem.tag) != "Relationship":
            continue
        rid = elem.attrib.get("Id", "")
        target = elem.attrib.get("Target", "").replace("\\", "/")
        if not rid or not target:
            continue
        if target.startswith("/"):
            norm = target.lstrip("/")
        elif target.startswith("xl/"):
            norm = target
        else:
            norm = f"xl/{target.lstrip('./')}"
        rels[rid] = norm
    return rels


def _parse_shared_strings(raw: bytes) -> list[str]:
    strings: list[str] = []
    in_rph = 0
    in_si = False
    parts: list[str] = []

    for event, elem in ET.iterparse(io.BytesIO(raw), events=("start", "end")):
        lname = _local_name(elem.tag)
        if event == "start":
            if lname == "si":
                in_si = True
                parts = []
            elif lname == "rPh":
                in_rph += 1
        else:
            if lname == "rPh":
                in_rph = max(0, in_rph - 1)
            elif lname == "t" and in_si and in_rph == 0:
                if elem.text:
                    parts.append(elem.text)
            elif lname == "si":
                strings.append("".join(parts))
                in_si = False
                parts = []
                elem.clear()
    return strings


def _parse_styles(raw: bytes) -> list[bool]:
    root = ET.fromstring(raw)
    custom_fmts: dict[int, str] = {}
    for child in root:
        if _local_name(child.tag) == "numFmts":
            for nf in child:
                if _local_name(nf.tag) == "numFmt":
                    try:
                        fid = int(nf.attrib.get("numFmtId", "-1"))
                        custom_fmts[fid] = nf.attrib.get("formatCode", "")
                    except ValueError:
                        continue

    xf_is_date: list[bool] = []
    for child in root:
        if _local_name(child.tag) == "cellXfs":
            for xf in child:
                if _local_name(xf.tag) != "xf":
                    continue
                try:
                    fid = int(xf.attrib.get("numFmtId", "0"))
                except ValueError:
                    fid = 0
                if fid in BUILTIN_DATE_FMT_IDS:
                    xf_is_date.append(True)
                elif fid in custom_fmts and _is_date_format_code(custom_fmts[fid]):
                    xf_is_date.append(True)
                else:
                    xf_is_date.append(False)
            break
    return xf_is_date


def _extract_inline_str(c_elem: ET.Element) -> str:
    parts: list[str] = []

    def walk(node: ET.Element, in_rph: bool) -> None:
        lname = _local_name(node.tag)
        if lname == "rPh":
            return
        if lname == "t" and not in_rph and node.text:
            parts.append(node.text)
        for ch in node:
            walk(ch, in_rph or lname == "rPh")

    for ch in c_elem:
        if _local_name(ch.tag) == "is":
            walk(ch, False)
    return "".join(parts)


def _parse_worksheet(
    raw: bytes,
    shared_strings: list[str],
    xf_is_date: list[bool],
    date1904: bool,
) -> list[list[Any]]:
    rows: list[list[Any]] = []
    in_row = False
    row_cells: list[Any] = []
    last_col = -1

    for event, elem in ET.iterparse(io.BytesIO(raw), events=("start", "end")):
        lname = _local_name(elem.tag)
        if event == "start":
            if lname == "row":
                in_row = True
                row_cells = []
                last_col = -1
        else:
            if lname == "c" and in_row:
                col_idx = _parse_col_index(elem.attrib.get("r", ""))
                if col_idx < 0:
                    col_idx = last_col + 1
                while len(row_cells) <= col_idx:
                    row_cells.append(None)

                cell_type = elem.attrib.get("t", "")
                style_idx_raw = elem.attrib.get("s")
                v_elem = next((ch for ch in elem if _local_name(ch.tag) == "v"), None)
                v_text = v_elem.text if v_elem is not None else None

                val: Any = None
                if cell_type == "s":
                    if v_text is not None and v_text.strip() != "":
                        s_idx = int(v_text.strip())
                        val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                elif cell_type == "inlineStr":
                    val = _extract_inline_str(elem)
                elif cell_type == "str":
                    val = "" if v_text is None else v_text
                elif cell_type == "b":
                    if v_text is not None and v_text.strip() != "":
                        val = bool(int(v_text.strip()))
                elif cell_type == "e":
                    val = None
                else:
                    if v_text is not None and v_text.strip() != "":
                        num = float(v_text.strip())
                        is_date = False
                        if style_idx_raw is not None and style_idx_raw.isdigit():
                            s_i = int(style_idx_raw)
                            if 0 <= s_i < len(xf_is_date):
                                is_date = xf_is_date[s_i]
                        if is_date:
                            val = _excel_serial_to_datetime(num, date1904=date1904)
                        elif num.is_integer():
                            val = int(num)
                        else:
                            val = num

                row_cells[col_idx] = val
                last_col = col_idx
                elem.clear()
            elif lname == "row" and in_row:
                if any(cell is not None and str(cell).strip() != "" for cell in row_cells):
                    rows.append(row_cells)
                in_row = False
                row_cells = []
                elem.clear()

    return rows


def read_xlsx_sheets(path: Path) -> list[tuple[str, list[list[Any]]]]:
    """Read an `.xlsx`/`.xlsm` workbook strictly read-only into ``[(sheet_name, rows), ...]``."""
    sheets_out: list[tuple[str, list[list[Any]]]] = []
    cumulative = [0]

    with zipfile.ZipFile(path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ENTRIES:
            raise SecurityBoundaryError(
                f"Archive exceeds maximum entry count ({len(infos)} > {MAX_ENTRIES})."
            )
        names = set(zf.namelist())
        if "xl/workbook.xml" not in names:
            raise ValueError(f"Invalid .xlsx archive (missing xl/workbook.xml): {path}")

        wb_raw = _read_zip_entry_guarded(zf, "xl/workbook.xml", cumulative)
        wb_root = ET.fromstring(wb_raw)

        date1904 = False
        sheet_specs: list[tuple[str, str]] = []
        for elem in wb_root.iter():
            lname = _local_name(elem.tag)
            if lname == "workbookPr":
                d_attr = elem.attrib.get("date1904", "0").strip().lower()
                date1904 = d_attr in {"1", "true"}
            elif lname == "sheet":
                sname = elem.attrib.get("name", "Sheet")
                rid = ""
                for k, v in elem.attrib.items():
                    if k == "id" or k.endswith("}id"):
                        rid = v
                        break
                if rid:
                    sheet_specs.append((sname, rid))

        rels: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_raw = _read_zip_entry_guarded(zf, "xl/_rels/workbook.xml.rels", cumulative)
            rels = _parse_rels(rels_raw)

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_raw = _read_zip_entry_guarded(zf, "xl/sharedStrings.xml", cumulative)
            shared_strings = _parse_shared_strings(ss_raw)

        xf_is_date: list[bool] = []
        if "xl/styles.xml" in names:
            st_raw = _read_zip_entry_guarded(zf, "xl/styles.xml", cumulative)
            xf_is_date = _parse_styles(st_raw)

        for idx, (sname, rid) in enumerate(sheet_specs, start=1):
            target = rels.get(rid, f"xl/worksheets/sheet{idx}.xml")
            if target not in names:
                continue
            sheet_raw = _read_zip_entry_guarded(zf, target, cumulative)
            rows = _parse_worksheet(sheet_raw, shared_strings, xf_is_date, date1904)
            sheets_out.append((sname, rows))

    return sheets_out


def _col_letters(idx: int) -> str:
    n = idx + 1
    out = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def write_minimal_xlsx(path: Path, sheets: dict[str, list[list[Any]]]) -> None:
    """Write a valid `.xlsx` workbook using only Python stdlib (for tests and fixtures)."""
    shared_strings: list[str] = []
    ss_index: dict[str, int] = {}

    def intern_str(s: str) -> int:
        if s not in ss_index:
            ss_index[s] = len(shared_strings)
            shared_strings.append(s)
        return ss_index[s]

    sheet_entries: list[tuple[str, str]] = []
    for s_idx, (sname, rows) in enumerate(sheets.items(), start=1):
        row_xmls: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            cell_xmls: list[str] = []
            for c_idx, val in enumerate(row):
                if val is None:
                    continue
                ref = f"{_col_letters(c_idx)}{r_idx}"
                if isinstance(val, bool):
                    cell_xmls.append(f'<c r="{ref}" t="b"><v>{1 if val else 0}</v></c>')
                elif isinstance(val, (dt.datetime, dt.date)):
                    if isinstance(val, dt.datetime):
                        delta = val.replace(tzinfo=None) - dt.datetime(1899, 12, 30)
                        serial = delta.days + delta.seconds / 86400.0
                    else:
                        serial = (val - dt.date(1899, 12, 30)).days
                    cell_xmls.append(f'<c r="{ref}" s="1"><v>{serial}</v></c>')
                elif isinstance(val, (int, float)):
                    cell_xmls.append(f'<c r="{ref}"><v>{val}</v></c>')
                else:
                    sid = intern_str(str(val))
                    cell_xmls.append(f'<c r="{ref}" t="s"><v>{sid}</v></c>')
            row_xmls.append(f'<row r="{r_idx}">{"".join(cell_xmls)}</row>')
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>'
        )
        sheet_entries.append((sname, sheet_xml))

    content_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(sheet_entries) + 1)
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        f"{content_overrides}</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )
    wb_sheets = "".join(
        f'<sheet name="{xml_escape(sname)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (sname, _) in enumerate(sheet_entries, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets}</sheets></workbook>"
    )
    wb_rels_items = "".join(
        f'<Relationship Id="rId{i}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheet_entries) + 1)
    ) + (
        f'<Relationship Id="rId{len(sheet_entries)+1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        f'<Relationship Id="rId{len(sheet_entries)+2}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{wb_rels_items}</Relationships>"
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="14" applyNumberFormat="1"/></cellXfs>'
        "</styleSheet>"
    )
    ss_items = "".join(f"<si><t>{xml_escape(s)}</t></si>" for s in shared_strings)
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">{ss_items}</sst>'
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels.encode("utf-8"))
        zf.writestr("xl/styles.xml", styles_xml.encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", ss_xml.encode("utf-8"))
        for i, (_, sxml) in enumerate(sheet_entries, start=1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", sxml.encode("utf-8"))
