"""Static external knowledge prior ingestor (DDL, SQL JOIN history, and Data Dictionaries)."""
from __future__ import annotations

from contextlib import closing
import csv
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from .budget import fit
from .ingest import sanitize_identifier
from .store import assert_safe_path, connect_rw, load_catalog
from .xlsx_reader import read_xlsx_sheets

SQL_KEYWORDS = frozenset(
    {
        "ON",
        "WHERE",
        "INNER",
        "LEFT",
        "RIGHT",
        "FULL",
        "OUTER",
        "CROSS",
        "JOIN",
        "USING",
        "GROUP",
        "ORDER",
        "HAVING",
        "UNION",
        "EXCEPT",
        "INTERSECT",
        "SELECT",
        "FROM",
        "WITH",
        "AS",
        "SET",
        "VALUES",
        "INTO",
        "NOLOCK",
        "AND",
        "OR",
        "CASE",
        "WHEN",
        "THEN",
        "ELSE",
        "END",
    }
)

SUPPORTED_PRIOR_EXTS = frozenset({".sql", ".csv", ".tsv", ".xlsx", ".xlsm", ".json"})

IDENT_PART = r'(?:\[[^\]]+\]|"[^"]+"|`[^`]+`|[A-Za-z_][A-Za-z0-9_$#]*)'
QUALIFIED_IDENT = rf"{IDENT_PART}(?:\s*\.\s*{IDENT_PART}){{0,2}}"

CREATE_TABLE_RE = re.compile(
    rf"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({QUALIFIED_IDENT})\s*\(",
    re.IGNORECASE,
)
ALTER_FK_RE = re.compile(
    rf"\bALTER\s+TABLE\s+({QUALIFIED_IDENT})\s+ADD\s+(?:CONSTRAINT\s+({IDENT_PART})\s+)?FOREIGN\s+KEY\s*\(([^)]+)\)\s*REFERENCES\s+({QUALIFIED_IDENT})(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)
COMMENT_TABLE_RE = re.compile(
    rf"\bCOMMENT\s+ON\s+TABLE\s+({QUALIFIED_IDENT})\s+IS\s+'((?:''|[^'])*)'",
    re.IGNORECASE,
)
COMMENT_COL_RE = re.compile(
    rf"\bCOMMENT\s+ON\s+COLUMN\s+({QUALIFIED_IDENT})\s+IS\s+'((?:''|[^'])*)'",
    re.IGNORECASE,
)
TABLE_FK_RE = re.compile(
    rf"^(?:CONSTRAINT\s+({IDENT_PART})\s+)?FOREIGN\s+KEY\s*\(([^)]+)\)\s*REFERENCES\s+({QUALIFIED_IDENT})(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)
TABLE_PK_RE = re.compile(
    rf"^(?:CONSTRAINT\s+{IDENT_PART}\s+)?PRIMARY\s+KEY(?:\s+(?:CLUSTERED|NONCLUSTERED))?\s*\(([^)]+)\)",
    re.IGNORECASE,
)
INLINE_REF_RE = re.compile(
    rf"\bREFERENCES\s+({QUALIFIED_IDENT})(?:\s*\(\s*({IDENT_PART})\s*\))?",
    re.IGNORECASE,
)
FROM_JOIN_RE = re.compile(
    rf"\b(?:FROM|(?:INNER|LEFT|RIGHT|FULL|CROSS)?\s*(?:OUTER\s+)?JOIN)\s+({QUALIFIED_IDENT})(?:\s+(?:AS\s+)?([A-Za-z_][A-Za-z0-9_]*))?",
    re.IGNORECASE,
)
ON_BLOCK_RE = re.compile(
    r"\bON\b([\s\S]+?)(?=\b(?:INNER|LEFT|RIGHT|FULL|CROSS)?\s*(?:OUTER\s+)?JOIN\b|\bWHERE\b|\bGROUP\s+BY\b|\bORDER\s+BY\b|\bHAVING\b|\bUNION\b|;|\)|$)",
    re.IGNORECASE,
)
EQ_PAIR_RE = re.compile(
    rf"({IDENT_PART})\s*\.\s*({IDENT_PART})\s*=\s*({IDENT_PART})\s*\.\s*({IDENT_PART})",
    re.IGNORECASE,
)
SP_EXTENDED_RE = re.compile(
    r"sp_addextendedproperty[\s\S]*?@value\s*=\s*N?'((?:''|[^'])*)'[\s\S]*?@level1type\s*=\s*N?'TABLE'\s*,\s*@level1name\s*=\s*N?'([^']+)'(?:\s*,\s*@level2type\s*=\s*N?'COLUMN'\s*,\s*@level2name\s*=\s*N?'([^']+)')?",
    re.IGNORECASE,
)


def _unquote_ident(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) >= 2 and (
        (s[0] == "[" and s[-1] == "]")
        or (s[0] == '"' and s[-1] == '"')
        or (s[0] == "`" and s[-1] == "`")
    ):
        return s[1:-1].strip()
    return s


def _leaf_ident(raw: str) -> str:
    parts = [p.strip() for p in re.split(r"\s*\.\s*", (raw or "").strip()) if p.strip()]
    if not parts:
        return ""
    return _unquote_ident(parts[-1])


def _strip_sql_comments_preserve_strings(sql: str) -> str:
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
        elif ch in ("'", '"', "["):
            end_ch = "]" if ch == "[" else ch
            out.append(ch)
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == end_ch:
                    if end_ch in ("'", '"') and i + 1 < n and sql[i + 1] == end_ch:
                        i += 1
                        out.append(sql[i])
                        i += 1
                        continue
                    i += 1
                    break
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _extract_balanced_parens(text: str, open_idx: int) -> tuple[str, int] | None:
    depth = 0
    i = open_idx
    n = len(text)
    in_sq = False
    while i < n:
        ch = text[i]
        if ch == "'":
            in_sq = not in_sq
        elif not in_sq:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return text[open_idx + 1 : i], i + 1
        i += 1
    return None


def _split_top_level_commas(body: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    in_sq = False
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "'":
            in_sq = not in_sq
            buf.append(ch)
        elif not in_sq:
            if ch in ("(", "["):
                depth += 1
                buf.append(ch)
            elif ch in (")", "]"):
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                seg = "".join(buf).strip()
                if seg:
                    items.append(seg)
                buf.clear()
            else:
                buf.append(ch)
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


class _PriorAccumulator:
    def __init__(self, catalog: dict[str, dict[str, Any]]) -> None:
        self.catalog = catalog
        self.table_alias_to_canon: dict[str, str] = {}
        self.col_alias_by_table: dict[str, dict[str, str]] = {}
        for tbl, tinfo in catalog.items():
            self.table_alias_to_canon[tbl.lower()] = tbl
            orig = str(tinfo.get("original_name") or "").strip().lower()
            if orig:
                self.table_alias_to_canon.setdefault(orig, tbl)
                self.table_alias_to_canon.setdefault(sanitize_identifier(orig, "table"), tbl)
            col_map: dict[str, str] = {}
            for cname, cinfo in tinfo.get("columns", {}).items():
                col_map[cname.lower()] = cname
                corig = str(cinfo.get("original_name") or "").strip().lower()
                if corig:
                    col_map.setdefault(corig, cname)
                    col_map.setdefault(sanitize_identifier(corig, "col"), cname)
            self.col_alias_by_table[tbl] = col_map

        self.tables: dict[str, dict[str, str]] = {}
        self.columns: dict[tuple[str, str], dict[str, Any]] = {}
        self.rels: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}

    def norm_table(self, raw: str) -> str:
        leaf = _leaf_ident(raw)
        if not leaf:
            return ""
        low = leaf.lower()
        if low in self.table_alias_to_canon:
            return self.table_alias_to_canon[low]
        san = sanitize_identifier(leaf, fallback_prefix="table")
        return self.table_alias_to_canon.get(san, san)

    def norm_col(self, tbl: str, raw: str) -> str:
        leaf = _leaf_ident(raw)
        if not leaf:
            return ""
        col_map = self.col_alias_by_table.get(tbl, {})
        low = leaf.lower()
        if low in col_map:
            return col_map[low]
        san = sanitize_identifier(leaf, fallback_prefix="col")
        return col_map.get(san, san)

    def add_table(self, raw_table: str, description: str = "", grain_hint: str = "", source_file: str = "") -> str:
        tbl = self.norm_table(raw_table)
        if not tbl:
            return ""
        cur = self.tables.setdefault(
            tbl, {"description": "", "grain_hint": "", "source_file": source_file}
        )
        if description and not cur["description"]:
            cur["description"] = description.strip()
        if grain_hint and not cur["grain_hint"]:
            cur["grain_hint"] = grain_hint.strip()
        if source_file and not cur["source_file"]:
            cur["source_file"] = source_file
        return tbl

    def add_column(
        self,
        raw_table: str,
        raw_col: str,
        *,
        role_hint: str = "",
        description: str = "",
        enum_hint: str = "",
        is_pk_hint: bool = False,
        source_file: str = "",
    ) -> tuple[str, str]:
        tbl = self.norm_table(raw_table)
        if not tbl:
            return "", ""
        col = self.norm_col(tbl, raw_col)
        if not col:
            return tbl, ""
        cur = self.columns.setdefault(
            (tbl, col),
            {
                "role_hint": "",
                "description": "",
                "enum_hint": "",
                "is_pk_hint": 0,
                "source_file": source_file,
            },
        )
        if role_hint and not cur["role_hint"]:
            cur["role_hint"] = role_hint.strip()
        if description and not cur["description"]:
            cur["description"] = description.strip()
        if enum_hint and not cur["enum_hint"]:
            cur["enum_hint"] = enum_hint.strip()
        if is_pk_hint:
            cur["is_pk_hint"] = 1
        if source_file and not cur["source_file"]:
            cur["source_file"] = source_file
        return tbl, col

    def add_rel(
        self,
        raw_src_tbl: str,
        raw_src_cols: list[str],
        raw_tgt_tbl: str,
        raw_tgt_cols: list[str],
        *,
        prior_kind: str,
        constraint_name: str = "",
        source_file: str = "",
        increment: int = 1,
    ) -> None:
        stbl = self.norm_table(raw_src_tbl)
        ttbl = self.norm_table(raw_tgt_tbl)
        if not stbl or not ttbl or not raw_src_cols:
            return
        scols = [self.norm_col(stbl, c) for c in raw_src_cols]
        if raw_tgt_cols:
            tcols = [self.norm_col(ttbl, c) for c in raw_tgt_cols]
        else:
            # Infer single target column if omitted in DDL
            tcols = [scols[0]]
        if not scols[0] or not tcols[0]:
            return
        pairs = [[sc, tc] for sc, tc in zip(scols[1:], tcols[1:]) if sc and tc]
        key = (stbl, scols[0], ttbl, tcols[0], prior_kind)
        if key in self.rels:
            self.rels[key]["frequency"] += increment
            if constraint_name and not self.rels[key]["constraint_name"]:
                self.rels[key]["constraint_name"] = _unquote_ident(constraint_name)
            existing_pairs = self.rels[key]["extra_join_pairs"]
            for p in pairs:
                if p not in existing_pairs:
                    existing_pairs.append(p)
        else:
            self.rels[key] = {
                "frequency": increment,
                "constraint_name": _unquote_ident(constraint_name),
                "extra_join_pairs": pairs,
                "source_file": source_file,
            }


def _parse_sql_file(path: Path, acc: _PriorAccumulator) -> None:
    raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
    src_name = path.name
    cleaned = _strip_sql_comments_preserve_strings(raw_text)

    # 1. Extract SQL Server sp_addextendedproperty and COMMENT ON descriptions
    for m in COMMENT_TABLE_RE.finditer(cleaned):
        acc.add_table(m.group(1), description=m.group(2).replace("''", "'"), source_file=src_name)
    for m in COMMENT_COL_RE.finditer(cleaned):
        parts = [p.strip() for p in re.split(r"\s*\.\s*", m.group(1)) if p.strip()]
        if len(parts) >= 2:
            acc.add_column(
                parts[-2],
                parts[-1],
                description=m.group(2).replace("''", "'"),
                source_file=src_name,
            )
    for m in SP_EXTENDED_RE.finditer(cleaned):
        desc = m.group(1).replace("''", "'")
        tbl = m.group(2)
        col = m.group(3)
        if col:
            acc.add_column(tbl, col, description=desc, source_file=src_name)
        else:
            acc.add_table(tbl, description=desc, source_file=src_name)

    # 2. Parse CREATE TABLE blocks (PKs, inline REFERENCES, table-level composite FKs)
    for m in CREATE_TABLE_RE.finditer(cleaned):
        raw_tbl = m.group(1)
        tbl = acc.add_table(raw_tbl, source_file=src_name)
        paren_idx = m.end() - 1
        bal = _extract_balanced_parens(cleaned, paren_idx)
        if bal is None:
            continue
        body, _ = bal
        for entry in _split_top_level_commas(body):
            pk_m = TABLE_PK_RE.match(entry)
            if pk_m:
                for pk_col in _split_top_level_commas(pk_m.group(1)):
                    acc.add_column(tbl, pk_col, role_hint="primary_key", is_pk_hint=True, source_file=src_name)
                continue
            fk_m = TABLE_FK_RE.match(entry)
            if fk_m:
                cname = fk_m.group(1) or ""
                scols = _split_top_level_commas(fk_m.group(2))
                tgt_tbl = fk_m.group(3)
                tcols = _split_top_level_commas(fk_m.group(4)) if fk_m.group(4) else []
                acc.add_rel(
                    tbl,
                    scols,
                    tgt_tbl,
                    tcols,
                    prior_kind="ddl_fk",
                    constraint_name=cname,
                    source_file=src_name,
                )
                for sc in scols:
                    acc.add_column(tbl, sc, role_hint="foreign_key", source_file=src_name)
                continue
            # Column definition
            col_m = re.match(rf"^({IDENT_PART})\b", entry)
            if not col_m:
                continue
            col_name = col_m.group(1)
            if col_name.upper() in {"CONSTRAINT", "PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "INDEX", "KEY"}:
                continue
            is_pk = bool(re.search(r"\bPRIMARY\s+KEY\b", entry, re.IGNORECASE))
            acc.add_column(
                tbl,
                col_name,
                role_hint="primary_key" if is_pk else "",
                is_pk_hint=is_pk,
                source_file=src_name,
            )
            ref_m = INLINE_REF_RE.search(entry)
            if ref_m:
                acc.add_rel(
                    tbl,
                    [col_name],
                    ref_m.group(1),
                    [ref_m.group(2)] if ref_m.group(2) else [],
                    prior_kind="ddl_fk",
                    source_file=src_name,
                )
                acc.add_column(tbl, col_name, role_hint="foreign_key", source_file=src_name)

    # 3. Parse ALTER TABLE ... FOREIGN KEY
    for m in ALTER_FK_RE.finditer(cleaned):
        src_tbl = m.group(1)
        cname = m.group(2) or ""
        scols = _split_top_level_commas(m.group(3))
        tgt_tbl = m.group(4)
        tcols = _split_top_level_commas(m.group(5)) if m.group(5) else []
        acc.add_rel(
            src_tbl,
            scols,
            tgt_tbl,
            tcols,
            prior_kind="ddl_fk",
            constraint_name=cname,
            source_file=src_name,
        )
        for sc in scols:
            acc.add_column(src_tbl, sc, role_hint="foreign_key", source_file=src_name)

    # 4. Mine historical FROM / JOIN ... ON predicates per batch/statement
    blocks = [b.strip() for b in re.split(r";|\bGO\b", cleaned, flags=re.IGNORECASE) if b.strip()]
    for block in blocks:
        alias_map: dict[str, str] = {}
        for jm in FROM_JOIN_RE.finditer(block):
            raw_t = jm.group(1)
            raw_a = jm.group(2)
            canon_t = acc.norm_table(raw_t)
            if not canon_t:
                continue
            leaf_t = _leaf_ident(raw_t).lower()
            alias_map[leaf_t] = canon_t
            alias_map[canon_t] = canon_t
            if raw_a and raw_a.upper() not in SQL_KEYWORDS:
                alias_map[raw_a.lower()] = canon_t

        if not alias_map:
            continue

        for on_m in ON_BLOCK_RE.finditer(block):
            on_body = on_m.group(1)
            grouped: dict[tuple[str, str], list[tuple[str, str]]] = {}
            for pm in EQ_PAIR_RE.finditer(on_body):
                a1 = _unquote_ident(pm.group(1)).lower()
                c1 = pm.group(2)
                a2 = _unquote_ident(pm.group(3)).lower()
                c2 = pm.group(4)
                t1 = alias_map.get(a1)
                t2 = alias_map.get(a2)
                if not t1 or not t2 or t1 == t2:
                    continue
                # Order deterministically or preserve first side
                grouped.setdefault((t1, t2), []).append((c1, c2))
            for (t1, t2), col_pairs in grouped.items():
                acc.add_rel(
                    t1,
                    [p[0] for p in col_pairs],
                    t2,
                    [p[1] for p in col_pairs],
                    prior_kind="sql_join",
                    source_file=src_name,
                    increment=1,
                )


def _ingest_dict_rows(rows: list[dict[str, Any]], source_name: str, acc: _PriorAccumulator) -> None:
    fk_groups: dict[tuple[str, str, str], list[tuple[int, str, str]]] = {}

    for idx, raw_row in enumerate(rows):
        norm_row = {
            sanitize_identifier(k, "col"): ("" if v is None else str(v).strip())
            for k, v in raw_row.items()
            if k is not None
        }
        tbl = (
            norm_row.get("table_name")
            or norm_row.get("table")
            or norm_row.get("entity")
            or ""
        )
        col = (
            norm_row.get("column_name")
            or norm_row.get("column")
            or norm_row.get("field")
            or ""
        )
        tbl_desc = norm_row.get("table_description") or ""
        grain = norm_row.get("grain_hint") or norm_row.get("grain") or ""
        desc = (
            norm_row.get("description")
            or norm_row.get("ms_description")
            or norm_row.get("comment")
            or ""
        )
        role = norm_row.get("role") or norm_row.get("role_hint") or ""
        enums = norm_row.get("enum_values") or norm_row.get("valid_values") or norm_row.get("enum_hint") or ""
        pk_raw = (norm_row.get("is_primary_key") or norm_row.get("is_pk") or norm_row.get("pk") or "").lower()
        is_pk = pk_raw in {"1", "true", "yes", "y"}

        if tbl:
            acc.add_table(tbl, description=tbl_desc or (desc if not col else ""), grain_hint=grain, source_file=source_name)
        if tbl and col:
            acc.add_column(
                tbl,
                col,
                role_hint=role or ("primary_key" if is_pk else ""),
                description=desc,
                enum_hint=enums,
                is_pk_hint=is_pk,
                source_file=source_name,
            )

        fk_tgt_tbl = norm_row.get("fk_target_table") or norm_row.get("references_table") or ""
        fk_tgt_col = norm_row.get("fk_target_column") or norm_row.get("references_column") or ""
        fk_cname = norm_row.get("fk_constraint_name") or norm_row.get("constraint_name") or ""
        fk_ord_raw = norm_row.get("fk_ordinal") or str(idx)
        try:
            fk_ord = int(fk_ord_raw)
        except ValueError:
            fk_ord = idx

        if tbl and col and fk_tgt_tbl and fk_tgt_col:
            group_key = (
                acc.norm_table(tbl),
                fk_cname or f"__row_{idx}",
                acc.norm_table(fk_tgt_tbl),
            )
            fk_groups.setdefault(group_key, []).append((fk_ord, col, fk_tgt_col))

    for (stbl, cname, ttbl), items in fk_groups.items():
        items.sort(key=lambda x: x[0])
        actual_cname = "" if cname.startswith("__row_") else cname
        acc.add_rel(
            stbl,
            [x[1] for x in items],
            ttbl,
            [x[2] for x in items],
            prior_kind="dictionary_fk",
            constraint_name=actual_cname,
            source_file=source_name,
        )


def _parse_tabular_file(path: Path, acc: _PriorAccumulator) -> None:
    ext = path.suffix.lower()
    src_name = path.name
    if ext in {".csv", ".tsv"}:
        delim = "\t" if ext == ".tsv" else ","
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh, delimiter=delim)
            _ingest_dict_rows(list(reader), src_name, acc)
    elif ext == ".json":
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        rows = raw if isinstance(raw, list) else raw.get("columns", []) if isinstance(raw, dict) else []
        if isinstance(rows, list):
            _ingest_dict_rows([r for r in rows if isinstance(r, dict)], src_name, acc)
    elif ext in {".xlsx", ".xlsm"}:
        for _sheet, grid in read_xlsx_sheets(path):
            if len(grid) < 2:
                continue
            headers = [str(h or "").strip() for h in grid[0]]
            dict_rows: list[dict[str, Any]] = []
            for r in grid[1:]:
                if not any(c is not None and str(c).strip() != "" for c in r):
                    continue
                dict_rows.append({headers[i]: (r[i] if i < len(r) else None) for i in range(len(headers))})
            _ingest_dict_rows(dict_rows, src_name, acc)


def ingest_priors(
    workspace: str,
    prior_path: str | Path,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Ingest external SQL DDL, historical JOIN views/queries, or Data Dictionaries into `_prior_*` tables."""
    safe_path = assert_safe_path(prior_path)
    if not safe_path.exists():
        raise FileNotFoundError(f"Prior path does not exist: {prior_path}")

    files: list[Path] = []
    if safe_path.is_file():
        files = [safe_path]
    else:
        for p in sorted(safe_path.rglob("*")):
            if p.is_file() and p.suffix.lower() in SUPPORTED_PRIOR_EXTS:
                assert_safe_path(p)
                files.append(p)
    if not files:
        raise ValueError(f"No supported prior files ({sorted(SUPPORTED_PRIOR_EXTS)}) found under: {prior_path}")

    with closing(connect_rw(workspace, base_dir=base_dir)) as conn:
        catalog = load_catalog(conn)
        acc = _PriorAccumulator(catalog)

        # Pre-seed accumulator with existing persisted priors so multiple ingest-priors calls accumulate cleanly
        for r in conn.execute("SELECT * FROM _prior_tables"):
            acc.add_table(r["table_name"], description=r["description"], grain_hint=r["grain_hint"], source_file=r["source_file"])
        for r in conn.execute("SELECT * FROM _prior_columns"):
            acc.add_column(
                r["table_name"],
                r["column_name"],
                role_hint=r["role_hint"],
                description=r["description"],
                enum_hint=r["enum_hint"],
                is_pk_hint=bool(r["is_pk_hint"]),
                source_file=r["source_file"],
            )
        for r in conn.execute("SELECT * FROM _prior_relationships"):
            extra = json.loads(r["extra_join_pairs_json"] or "[]")
            acc.add_rel(
                r["source_table"],
                [r["source_column"], *[p[0] for p in extra]],
                r["target_table"],
                [r["target_column"], *[p[1] for p in extra]],
                prior_kind=r["prior_kind"],
                constraint_name=r["constraint_name"],
                source_file=r["source_file"],
                increment=int(r["frequency"] or 1),
            )

        parsed_files: list[str] = []
        for fpath in files:
            ext = fpath.suffix.lower()
            if ext == ".sql":
                _parse_sql_file(fpath, acc)
            elif ext in SUPPORTED_PRIOR_EXTS:
                _parse_tabular_file(fpath, acc)
            parsed_files.append(str(fpath))

        with conn:
            conn.executemany(
                """INSERT INTO _prior_tables (table_name, description, grain_hint, source_file)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(table_name) DO UPDATE SET
                     description = CASE WHEN excluded.description != '' THEN excluded.description ELSE _prior_tables.description END,
                     grain_hint = CASE WHEN excluded.grain_hint != '' THEN excluded.grain_hint ELSE _prior_tables.grain_hint END,
                     source_file = CASE WHEN excluded.source_file != '' THEN excluded.source_file ELSE _prior_tables.source_file END""",
                [
                    (tbl, info["description"], info["grain_hint"], info["source_file"])
                    for tbl, info in sorted(acc.tables.items())
                ],
            )
            conn.executemany(
                """INSERT INTO _prior_columns (table_name, column_name, role_hint, description, enum_hint, is_pk_hint, source_file)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(table_name, column_name) DO UPDATE SET
                     role_hint = CASE WHEN excluded.role_hint != '' THEN excluded.role_hint ELSE _prior_columns.role_hint END,
                     description = CASE WHEN excluded.description != '' THEN excluded.description ELSE _prior_columns.description END,
                     enum_hint = CASE WHEN excluded.enum_hint != '' THEN excluded.enum_hint ELSE _prior_columns.enum_hint END,
                     is_pk_hint = MAX(_prior_columns.is_pk_hint, excluded.is_pk_hint),
                     source_file = CASE WHEN excluded.source_file != '' THEN excluded.source_file ELSE _prior_columns.source_file END""",
                [
                    (
                        tbl,
                        col,
                        info["role_hint"],
                        info["description"],
                        info["enum_hint"],
                        info["is_pk_hint"],
                        info["source_file"],
                    )
                    for (tbl, col), info in sorted(acc.columns.items())
                ],
            )
            conn.execute("DELETE FROM _prior_relationships")
            conn.executemany(
                """INSERT INTO _prior_relationships
                   (source_table, source_column, target_table, target_column, prior_kind,
                    frequency, constraint_name, extra_join_pairs_json, source_file)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        stbl,
                        scol,
                        ttbl,
                        tcol,
                        pkind,
                        info["frequency"],
                        info["constraint_name"],
                        json.dumps(info["extra_join_pairs"]),
                        info["source_file"],
                    )
                    for (stbl, scol, ttbl, tcol, pkind), info in sorted(acc.rels.items())
                ],
            )

    return fit(
        {
            "ok": True,
            "workspace": workspace,
            "files_ingested": parsed_files,
            "prior_tables": len(acc.tables),
            "prior_columns": len(acc.columns),
            "prior_relationships": len(acc.rels),
        },
        list_field="files_ingested",
    )
