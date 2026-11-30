"""Read-only, SHA-256 idempotent multi-table ingestion into SQLite."""
from __future__ import annotations

from contextlib import closing
import csv
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
from typing import Any

from .budget import fit
from .store import _sqlite_ro_uri, connect_rw, quote_ident
from .xlsx_reader import read_xlsx_sheets

IDENT_CLEAN_RE = re.compile(r"[^a-z0-9_]+")
LEADING_ZERO_CODE_RE = re.compile(r"^0\d+$")
NUMERIC_STR_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def compute_file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def sanitize_identifier(raw: Any, fallback_prefix: str = "col", used: set[str] | None = None) -> str:
    """Convert an arbitrary header or sheet name into a safe, unique SQLite identifier."""
    text = str(raw or "").strip().lower()
    cleaned = IDENT_CLEAN_RE.sub("_", text).strip("_")
    if not cleaned:
        cleaned = fallback_prefix
    if cleaned[0].isdigit() or cleaned.startswith("_") or cleaned.startswith("sqlite_"):
        cleaned = f"{fallback_prefix}_{cleaned.lstrip('_')}"
    base = cleaned[:60]
    candidate = base
    if used is not None:
        idx = 2
        while candidate in used:
            candidate = f"{base}_{idx}"
            idx += 1
        used.add(candidate)
    return candidate


def _normalize_cell(val: Any) -> Any:
    """Convert cell values losslessly for SQLite without coercing codes or dates silently."""
    if val is None:
        return None
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, float):
        if math.isnan(val):
            return None
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, dt.datetime):
        if val.hour == 0 and val.minute == 0 and val.second == 0 and val.microsecond == 0:
            return val.date().isoformat()
        return val.replace(tzinfo=None).isoformat(timespec="seconds")
    if isinstance(val, dt.date):
        return val.isoformat()
    if isinstance(val, dt.time):
        return val.isoformat(timespec="seconds")
    return str(val)


def _infer_column_storage(values: list[Any]) -> tuple[str, str, list[Any]]:
    """Determine (sqlite_type, logical_type, coerced_values) preserving leading-zero strings."""
    non_null = [v for v in values if v is not None and v != ""]
    if not non_null:
        return "TEXT", "empty", [None if v == "" else v for v in values]

    # Native numeric check (e.g. from Excel or Parquet)
    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_null):
        return "INTEGER", "integer", [None if v == "" else v for v in values]
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_null):
        return "REAL", "number", [None if v == "" else float(v) if v is not None else None for v in values]

    # String-backed CSV check: coerce to numeric ONLY if every non-null value is numeric
    # and NONE has significant leading zeros like '007' or '015SI861'.
    if all(isinstance(v, str) for v in non_null):
        stripped = [v.strip() for v in non_null]
        if all(
            NUMERIC_STR_RE.fullmatch(s) and not LEADING_ZERO_CODE_RE.fullmatch(s.lstrip("+-"))
            for s in stripped
        ):
            is_all_int = all("." not in s and "e" not in s.lower() for s in stripped)
            coerced: list[Any] = []
            for v in values:
                if v is None or str(v).strip() == "":
                    coerced.append(None)
                elif is_all_int:
                    coerced.append(int(str(v).strip()))
                else:
                    coerced.append(float(str(v).strip()))
            return ("INTEGER", "integer", coerced) if is_all_int else ("REAL", "number", coerced)

    # Otherwise store verbatim strings (empty strings -> None for SQL NULL consistency)
    out_vals = [None if v is None or v == "" else str(v) for v in values]
    return "TEXT", "text", out_vals


def _write_table_to_store(
    conn: sqlite3.Connection,
    table_name: str,
    original_table_name: str,
    source_sha256: str,
    raw_headers: list[Any],
    rows: list[list[Any]],
) -> dict[str, Any]:
    """Create/replace one physical SQLite table and register its catalog metadata."""
    used_cols: set[str] = set()
    col_names = [sanitize_identifier(h, "col", used_cols) for h in raw_headers]
    orig_headers = [str(h if h is not None else f"col_{i+1}") for i, h in enumerate(raw_headers)]
    num_cols = len(col_names)

    columns_data: list[list[Any]] = [[] for _ in range(num_cols)]
    for row in rows:
        for idx in range(num_cols):
            val = row[idx] if idx < len(row) else None
            columns_data[idx].append(_normalize_cell(val))

    col_specs: list[tuple[str, str, str, str, list[Any]]] = []
    for idx, (cname, oname) in enumerate(zip(col_names, orig_headers)):
        sqlite_type, logical_type, coerced = _infer_column_storage(columns_data[idx])
        col_specs.append((cname, oname, sqlite_type, logical_type, coerced))

    conn.execute(f"DROP TABLE IF EXISTS {quote_ident(table_name)}")
    col_defs = ", ".join(f"{quote_ident(c[0])} {c[2]}" for c in col_specs)
    conn.execute(f"CREATE TABLE {quote_ident(table_name)} ({col_defs})")

    row_count = len(rows)
    if row_count > 0 and num_cols > 0:
        placeholders = ", ".join(["?"] * num_cols)
        transposed = list(zip(*(c[4] for c in col_specs)))
        conn.executemany(
            f"INSERT INTO {quote_ident(table_name)} VALUES ({placeholders})",
            transposed,
        )

    conn.execute("DELETE FROM _catalog_columns WHERE table_name = ?", (table_name,))
    conn.execute(
        """INSERT INTO _catalog_tables (table_name, original_name, source_sha256, row_count)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(table_name) DO UPDATE SET
               original_name = excluded.original_name,
               source_sha256 = excluded.source_sha256,
               row_count = excluded.row_count,
               profiled_at = NULL""",
        (table_name, original_table_name, source_sha256, row_count),
    )
    conn.executemany(
        """INSERT INTO _catalog_columns
           (table_name, column_name, original_name, ordinal_position, sqlite_type, logical_type)
           VALUES (?, ?, ?, ?, ?, ?)""",
        [
            (table_name, cname, oname, idx + 1, stype, ltype)
            for idx, (cname, oname, stype, ltype, _) in enumerate(col_specs)
        ],
    )
    return {
        "table_name": table_name,
        "original_name": original_table_name,
        "row_count": row_count,
        "column_count": num_cols,
    }


def _select_excel_header_row(grid: list[list[Any]]) -> int:
    """Pick the header row index in the top 10 rows of a sheet.

    Many enterprise workbooks put a single report title in row 1 and actual column
    headers in row 2..6. Picks the earliest row among the top 10 that attains at
    least 75% of the maximum non-empty string cell count seen in the top 10 rows.
    """
    probe = grid[: min(10, len(grid))]
    counts = [
        sum(1 for cell in row if cell is not None and str(cell).strip() != "")
        for row in probe
    ]
    max_non_empty = max(counts, default=0)
    if max_non_empty <= 1:
        for idx, c in enumerate(counts):
            if c > 0:
                return idx
        return 0
    threshold = max(2, int(max_non_empty * 0.75))
    for idx, row in enumerate(probe):
        non_empty = [cell for cell in row if cell is not None and str(cell).strip() != ""]
        str_like = sum(1 for cell in non_empty if isinstance(cell, str))
        if len(non_empty) >= threshold and str_like >= max(1, len(non_empty) // 2):
            return idx
    return counts.index(max_non_empty)


def _ingest_xlsx(
    conn: sqlite3.Connection, path: Path, sha256: str, existing_tables: set[str]
) -> list[dict[str, Any]]:
    ingested: list[dict[str, Any]] = []
    for sheet_name, raw_rows in read_xlsx_sheets(path):
        if not raw_rows:
            continue
        header_idx = _select_excel_header_row(raw_rows)
        headers = raw_rows[header_idx]
        data_rows = raw_rows[header_idx + 1 :]
        # Trim trailing completely empty columns
        max_col = 0
        for r in [headers, *data_rows]:
            for c_idx in range(len(r) - 1, -1, -1):
                if r[c_idx] is not None and str(r[c_idx]).strip() != "":
                    max_col = max(max_col, c_idx + 1)
                    break
        if max_col == 0:
            continue
        headers = [
            headers[i] if i < len(headers) and headers[i] is not None and str(headers[i]).strip() != ""
            else f"col_{i+1}"
            for i in range(max_col)
        ]
        trimmed_rows = [r[:max_col] for r in data_rows]
        t_name = sanitize_identifier(sheet_name, "table", existing_tables)
        ingested.append(
            _write_table_to_store(conn, t_name, sheet_name, sha256, headers, trimmed_rows)
        )
    return ingested


def _ingest_csv_or_tsv(
    conn: sqlite3.Connection,
    path: Path,
    sep: str,
    sha256: str,
    existing_tables: set[str],
) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh, delimiter=sep)
        raw_rows = list(reader)
    if not raw_rows:
        headers: list[Any] = []
        data_rows: list[list[Any]] = []
    else:
        headers = raw_rows[0]
        data_rows = [r for r in raw_rows[1:] if any(c != "" for c in r)]
    t_name = sanitize_identifier(path.stem, "table", existing_tables)
    return _write_table_to_store(conn, t_name, path.stem, sha256, headers, data_rows)


def _ingest_json_records(
    conn: sqlite3.Connection,
    path: Path,
    sha256: str,
    existing_tables: set[str],
    is_jsonl: bool,
) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8-sig")
    if is_jsonl:
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        loaded = json.loads(text)
        if isinstance(loaded, dict) and isinstance(loaded.get("rows"), list):
            records = loaded["rows"]
        elif isinstance(loaded, dict):
            records = [loaded]
        elif isinstance(loaded, list):
            records = loaded
        else:
            raise ValueError(f"Unsupported JSON tabular structure in {path}")
    headers: list[str] = []
    seen: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            raise ValueError(f"Expected JSON object rows in {path}")
        for k in rec.keys():
            ks = str(k)
            if ks not in seen:
                seen.add(ks)
                headers.append(ks)
    rows = [[rec.get(h) for h in headers] for rec in records]
    t_name = sanitize_identifier(path.stem, "table", existing_tables)
    return _write_table_to_store(conn, t_name, path.stem, sha256, headers, rows)


def _ingest_parquet(
    conn: sqlite3.Connection, path: Path, sha256: str, existing_tables: set[str]
) -> dict[str, Any]:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError(
            "Parquet ingestion requires optional 'pyarrow>=26.0.1'; convert to CSV/XLSX/SQLite or install pyarrow."
        ) from exc
    table = pq.read_table(path)
    pydict = table.to_pydict()
    headers = list(pydict.keys())
    num_rows = table.num_rows
    rows = [[pydict[h][r_idx] for h in headers] for r_idx in range(num_rows)]
    t_name = sanitize_identifier(path.stem, "table", existing_tables)
    return _write_table_to_store(conn, t_name, path.stem, sha256, headers, rows)


def _ingest_sqlite_file(
    conn: sqlite3.Connection, path: Path, sha256: str, existing_tables: set[str]
) -> list[dict[str, Any]]:
    src = sqlite3.connect(_sqlite_ro_uri(path), uri=True)
    ingested: list[dict[str, Any]] = []
    try:
        tbl_rows = src.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for (orig_tbl,) in tbl_rows:
            cur = src.execute(f"SELECT * FROM {quote_ident(orig_tbl)}")
            headers = [desc[0] for desc in (cur.description or [])]
            rows = [list(r) for r in cur.fetchall()]
            t_name = sanitize_identifier(orig_tbl, "table", existing_tables)
            ingested.append(
                _write_table_to_store(conn, t_name, orig_tbl, sha256, headers, rows)
            )
    finally:
        src.close()
    return ingested


def ingest_source(
    workspace: str,
    source_path: str | Path,
    base_dir: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Ingest a read-only file or directory of files into *workspace*."""
    target = Path(source_path).resolve()
    if not target.exists():
        raise FileNotFoundError(f"Source path does not exist: {source_path}")

    files: list[Path]
    if target.is_dir():
        supported = {".csv", ".tsv", ".xlsx", ".xlsm", ".json", ".jsonl", ".parquet", ".sqlite", ".sqlite3", ".db"}
        files = sorted(
            p for p in target.iterdir() if p.is_file() and p.suffix.lower() in supported
        )
        if not files:
            raise ValueError(f"No supported data files found in directory: {target}")
    else:
        files = [target]

    now = dt.datetime.now(dt.timezone.utc).isoformat()
    results: list[dict[str, Any]] = []

    with closing(connect_rw(workspace, base_dir=base_dir)) as conn:
        existing_tables = {
            row["table_name"]
            for row in conn.execute("SELECT table_name FROM _catalog_tables")
        }
        for file_path in files:
            sha = compute_file_sha256(file_path)
            prior = conn.execute(
                "SELECT tables_json, ingested_at FROM _meta_sources WHERE sha256 = ?",
                (sha,),
            ).fetchone()
            if prior and not force:
                results.append(
                    {
                        "source_path": str(file_path),
                        "sha256": sha,
                        "skipped": True,
                        "reason": "identical_sha256",
                        "tables": json.loads(prior["tables_json"]),
                    }
                )
                continue

            # If force-reingesting the same sha or replacing tables from an updated file at same path,
            # allow reusing table names previously owned by this source path.
            old_path_rows = conn.execute(
                "SELECT sha256, tables_json FROM _meta_sources WHERE source_path = ?",
                (str(file_path),),
            ).fetchall()
            for old_row in old_path_rows:
                for t_entry in json.loads(old_row["tables_json"]):
                    existing_tables.discard(t_entry["table_name"])

            suffix = file_path.suffix.lower()
            with conn:
                if suffix in {".xlsx", ".xlsm"}:
                    tables_out = _ingest_xlsx(conn, file_path, sha, existing_tables)
                    kind = "xlsx"
                elif suffix in {".csv", ".tsv"}:
                    sep = "\t" if suffix == ".tsv" else ","
                    tables_out = [_ingest_csv_or_tsv(conn, file_path, sep, sha, existing_tables)]
                    kind = suffix.lstrip(".")
                elif suffix in {".json", ".jsonl"}:
                    tables_out = [
                        _ingest_json_records(
                            conn, file_path, sha, existing_tables, is_jsonl=(suffix == ".jsonl")
                        )
                    ]
                    kind = suffix.lstrip(".")
                elif suffix == ".parquet":
                    tables_out = [_ingest_parquet(conn, file_path, sha, existing_tables)]
                    kind = "parquet"
                elif suffix in {".sqlite", ".sqlite3", ".db"}:
                    tables_out = _ingest_sqlite_file(conn, file_path, sha, existing_tables)
                    kind = "sqlite"
                else:
                    raise ValueError(f"Unsupported file extension: {suffix}")

                for old_row in old_path_rows:
                    if old_row["sha256"] != sha:
                        conn.execute(
                            "DELETE FROM _meta_sources WHERE sha256 = ?", (old_row["sha256"],)
                        )
                conn.execute(
                    """INSERT INTO _meta_sources (sha256, source_path, source_kind, tables_json, ingested_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(sha256) DO UPDATE SET
                           source_path = excluded.source_path,
                           tables_json = excluded.tables_json,
                           ingested_at = excluded.ingested_at""",
                    (sha, str(file_path), kind, json.dumps(tables_out), now),
                )

            results.append(
                {
                    "source_path": str(file_path),
                    "sha256": sha,
                    "skipped": False,
                    "tables": tables_out,
                }
            )

    return fit(
        {
            "ok": True,
            "workspace": workspace,
            "sources": results,
        },
        list_field="sources",
    )
