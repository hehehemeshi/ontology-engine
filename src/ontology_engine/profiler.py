"""Deterministic column profiler, term-family detector, and FK verifier."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from .budget import fit
from .store import connect_rw, load_catalog, quote_ident, workspace_db_path

# Ordered date/datetime patterns tested against non-null string columns
DATE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("YYYY-MM-DD", re.compile(r"^\d{4}-\d{2}-\d{2}\Z")),
    (
        "YYYY-MM-DDTHH:MM:SS",
        re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\Z"),
    ),
    (
        "YYYY-MM-DD HH:MM:SS",
        re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?\Z"),
    ),
    ("YYYY/MM/DD", re.compile(r"^\d{4}/\d{2}/\d{2}\Z")),
    ("MM/DD/YYYY", re.compile(r"^\d{2}/\d{2}/\d{4}\Z")),
]

FAMILY_TAGS = frozenset(
    {
        "old",
        "new",
        "archive",
        "archived",
        "backup",
        "bak",
        "tmp",
        "temp",
        "staging",
        "stage",
        "dev",
        "prod",
        "test",
        "legacy",
        "prev",
        "current",
        "curr",
        "raw",
        "clean",
        "copy",
        "hist",
        "historical",
    }
)
VERSION_TAG_RE = re.compile(r"^(?:v\d+|(?:19|20)\d{2}(?:_?q[1-4]|_?m\d{2}|\d{2})?)\Z")


def _is_family_tag(token: str) -> bool:
    low = token.lower()
    return low in FAMILY_TAGS or bool(VERSION_TAG_RE.fullmatch(low))


def extract_family_stem_and_tag(table_name: str) -> tuple[str, str]:
    """Split a sanitized table name into ``(base_stem, family_tag)``."""
    parts = [p for p in table_name.split("_") if p]
    if len(parts) <= 1:
        return table_name, ""

    prefix_tags: list[str] = []
    suffix_tags: list[str] = []

    while len(parts) > 1 and _is_family_tag(parts[0]):
        prefix_tags.append(parts.pop(0).lower())
    while len(parts) > 1 and _is_family_tag(parts[-1]):
        suffix_tags.insert(0, parts.pop().lower())

    stem = "_".join(parts) if parts else table_name
    tag = "_".join([*prefix_tags, *suffix_tags])
    return stem, tag


def _singularize(name: str) -> str:
    if name.endswith("ies") and len(name) > 4:
        return name[:-3] + "y"
    if name.endswith("ses") and len(name) > 4:
        return name[:-2]
    if name.endswith("s") and len(name) > 2 and not name.endswith("ss"):
        return name[:-1]
    return name


def _infer_date_format(conn: sqlite3.Connection, table_name: str, column_name: str) -> str | None:
    q_tbl = quote_ident(table_name)
    q_col = quote_ident(column_name)
    rows = conn.execute(
        f"SELECT DISTINCT {q_col} FROM {q_tbl} WHERE {q_col} IS NOT NULL LIMIT 200"
    ).fetchall()
    values = [str(r[0]).strip() for r in rows if r[0] is not None and str(r[0]).strip()]
    if not values:
        return None
    for fmt_name, pattern in DATE_PATTERNS:
        matches = sum(1 for v in values if pattern.fullmatch(v))
        if matches / len(values) >= 0.90:
            return fmt_name
    return None


def _profile_tables_and_columns(conn: sqlite3.Connection) -> tuple[int, int]:
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    tables = conn.execute(
        "SELECT table_name FROM _catalog_tables ORDER BY table_name"
    ).fetchall()
    table_count = 0
    col_count = 0

    for (tbl,) in tables:
        table_count += 1
        q_tbl = quote_ident(tbl)
        row_count = int(conn.execute(f"SELECT COUNT(*) FROM {q_tbl}").fetchone()[0])
        conn.execute(
            "UPDATE _catalog_tables SET row_count = ?, profiled_at = ? WHERE table_name = ?",
            (row_count, now, tbl),
        )

        cols = conn.execute(
            "SELECT column_name, sqlite_type FROM _catalog_columns WHERE table_name = ? ORDER BY ordinal_position",
            (tbl,),
        ).fetchall()

        for cname, stype in cols:
            col_count += 1
            q_col = quote_ident(cname)
            agg = conn.execute(
                f"""SELECT
                        COUNT({q_col}) AS non_null_count,
                        COUNT(DISTINCT {q_col}) AS distinct_count,
                        MIN({q_col}) AS min_val,
                        MAX({q_col}) AS max_val
                    FROM {q_tbl}"""
            ).fetchone()
            non_null = int(agg["non_null_count"] or 0)
            null_count = max(0, row_count - non_null)
            distinct_count = int(agg["distinct_count"] or 0)
            distinct_ratio = (distinct_count / non_null) if non_null > 0 else None
            is_unique = 1 if (non_null > 0 and null_count == 0 and distinct_count == non_null) else 0
            is_key_candidate = 1 if (distinct_ratio is not None and distinct_ratio >= 0.95 and non_null > 0) else 0

            min_value = None if agg["min_val"] is None else str(agg["min_val"])
            max_value = None if agg["max_val"] is None else str(agg["max_val"])

            sample_rows = conn.execute(
                f"SELECT DISTINCT {q_col} FROM {q_tbl} WHERE {q_col} IS NOT NULL ORDER BY {q_col} LIMIT 8"
            ).fetchall()
            samples: list[Any] = []
            for srow in sample_rows:
                val = srow[0]
                if isinstance(val, str) and len(val) > 200:
                    val = val[:197] + "..."
                samples.append(val)

            date_fmt = _infer_date_format(conn, tbl, cname) if stype == "TEXT" and non_null > 0 else None

            conn.execute(
                """UPDATE _catalog_columns
                   SET non_null_count = ?,
                       null_count = ?,
                       distinct_count = ?,
                       distinct_ratio = ?,
                       is_unique = ?,
                       is_key_candidate = ?,
                       min_value = ?,
                       max_value = ?,
                       date_format = ?,
                       sample_values_json = ?
                   WHERE table_name = ? AND column_name = ?""",
                (
                    non_null,
                    null_count,
                    distinct_count,
                    distinct_ratio,
                    is_unique,
                    is_key_candidate,
                    min_value,
                    max_value,
                    date_fmt,
                    json.dumps(samples, ensure_ascii=False, default=str),
                    tbl,
                    cname,
                ),
            )

    return table_count, col_count


def _detect_term_families(
    conn: sqlite3.Connection, catalog: dict[str, dict[str, Any]]
) -> tuple[dict[str, list[str]], dict[str, tuple[str, str]]]:
    """Group sibling version/archive tables sharing >=80% column overlap."""
    stem_tags: dict[str, tuple[str, str]] = {}
    by_stem: dict[str, list[str]] = {}
    for tbl in sorted(catalog):
        stem, tag = extract_family_stem_and_tag(tbl)
        stem_tags[tbl] = (stem, tag)
        by_stem.setdefault(stem, []).append(tbl)

    families: dict[str, list[str]] = {}
    conn.execute("UPDATE _catalog_tables SET term_family = NULL")

    for stem, tbls in by_stem.items():
        if len(tbls) < 2:
            continue
        # Only group tables that share >= 80% column name overlap with at least one sibling
        member_set: set[str] = set()
        col_sets = {t: set(catalog[t]["columns"].keys()) for t in tbls}
        for i, t1 in enumerate(tbls):
            for t2 in tbls[i + 1 :]:
                c1, c2 = col_sets[t1], col_sets[t2]
                union = c1 | c2
                if not union:
                    continue
                overlap = len(c1 & c2) / len(union)
                if overlap >= 0.80:
                    member_set.add(t1)
                    member_set.add(t2)
        if len(member_set) >= 2:
            ordered = sorted(member_set)
            families[stem] = ordered
            for t in ordered:
                conn.execute(
                    "UPDATE _catalog_tables SET term_family = ? WHERE table_name = ?",
                    (stem, t),
                )
                catalog[t]["term_family"] = stem

    return families, stem_tags


def _type_group(sqlite_type: str) -> str:
    if sqlite_type in ("INTEGER", "REAL"):
        return "numeric"
    return "text"


def _is_dense_short_int(col_info: dict[str, Any]) -> bool:
    if col_info["sqlite_type"] != "INTEGER":
        return False
    if col_info["distinct_count"] > 16 or col_info["non_null_count"] <= 0:
        return False
    try:
        mn = int(float(col_info["min_value"]))
        mx = int(float(col_info["max_value"]))
    except (TypeError, ValueError):
        return False
    return mn >= 0 and mx <= 16


def _explicit_fk_name_match(
    src_col: str, tgt_table: str, tgt_col: str, tgt_stem: str
) -> bool:
    if src_col == tgt_col:
        return True
    bases = {tgt_table, _singularize(tgt_table), tgt_stem, _singularize(tgt_stem)}
    if src_col in {f"{b}_id" for b in bases}:
        return True
    if tgt_col in {"id", "code", "no", "key", "num"}:
        if src_col in {f"{b}_{suf}" for b in bases for suf in ("id", "code", "no", "key", "num")}:
            return True
    for suf in ("_id", "_no", "_code", "_key", "_number"):
        if src_col.endswith(suf) and tgt_col.endswith(suf):
            src_prefix = src_col[: -len(suf)]
            tgt_prefix = tgt_col[: -len(suf)]
            if src_prefix and _singularize(src_prefix) == _singularize(tgt_prefix):
                return True
    return False


def _discover_foreign_keys(
    conn: sqlite3.Connection,
    catalog: dict[str, dict[str, Any]],
    stem_tags: dict[str, tuple[str, str]],
) -> list[dict[str, Any]]:
    conn.execute("DELETE FROM _catalog_fk_candidates")

    target_cols: list[tuple[str, str, dict[str, Any]]] = []
    source_cols: list[tuple[str, str, dict[str, Any]]] = []

    for tbl, t_info in sorted(catalog.items()):
        for cname, c_info in t_info["columns"].items():
            if c_info["non_null_count"] <= 0 or c_info["distinct_count"] <= 0:
                continue
            source_cols.append((tbl, cname, c_info))
            if c_info["is_key_candidate"] or c_info["is_unique"]:
                target_cols.append((tbl, cname, c_info))

    discovered: list[dict[str, Any]] = []
    for src_tbl, src_col, src_info in source_cols:
        src_stem, src_tag = stem_tags[src_tbl]
        src_family = catalog[src_tbl].get("term_family")
        src_tgroup = _type_group(src_info["sqlite_type"])

        for tgt_tbl, tgt_col, tgt_info in target_cols:
            if src_tbl == tgt_tbl and src_col == tgt_col:
                continue
            if src_tgroup != _type_group(tgt_info["sqlite_type"]):
                continue

            tgt_stem, tgt_tag = stem_tags[tgt_tbl]
            tgt_family = catalog[tgt_tbl].get("term_family")

            # Cross-copy guard: never link across differing version/copy tags or sibling table copies
            if src_tag and tgt_tag and src_tag != tgt_tag:
                continue
            if src_tbl != tgt_tbl and src_family and tgt_family and src_family == tgt_family:
                continue

            # Dense short integer guard & tiny-domain / 1-row text guard
            is_tiny_domain = (
                tgt_info["distinct_count"] <= 1
                or src_info["distinct_count"] <= 1
                or (tgt_info["sqlite_type"] == "TEXT" and tgt_info["distinct_count"] <= 3)
            )
            if is_tiny_domain or _is_dense_short_int(src_info) or _is_dense_short_int(tgt_info):
                if not _explicit_fk_name_match(src_col, tgt_tbl, tgt_col, tgt_stem):
                    continue

            q_src_tbl = quote_ident(src_tbl)
            q_src_col = quote_ident(src_col)
            q_tgt_tbl = quote_ident(tgt_tbl)
            q_tgt_col = quote_ident(tgt_col)

            intersect_count = int(
                conn.execute(
                    f"""SELECT COUNT(*) FROM (
                            SELECT DISTINCT {q_src_col} AS v FROM {q_src_tbl} WHERE {q_src_col} IS NOT NULL
                            INTERSECT
                            SELECT DISTINCT {q_tgt_col} AS v FROM {q_tgt_tbl} WHERE {q_tgt_col} IS NOT NULL
                        )"""
                ).fetchone()[0]
            )
            containment = intersect_count / src_info["distinct_count"]
            if containment < 0.80:
                continue

            join_match_count = int(
                conn.execute(
                    f"""SELECT COUNT(*) FROM {q_src_tbl} AS s
                        JOIN {q_tgt_tbl} AS t ON s.{q_src_col} = t.{q_tgt_col}"""
                ).fetchone()[0]
            )
            if join_match_count <= 0:
                continue

            join_match_ratio = join_match_count / src_info["non_null_count"]
            cardinality = "one_to_one" if src_info["is_unique"] else "many_to_one"

            conn.execute(
                """INSERT INTO _catalog_fk_candidates
                   (source_table, source_column, target_table, target_column,
                    containment, join_match_count, join_match_ratio, cardinality)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    src_tbl,
                    src_col,
                    tgt_tbl,
                    tgt_col,
                    round(containment, 6),
                    join_match_count,
                    round(join_match_ratio, 6),
                    cardinality,
                ),
            )
            discovered.append(
                {
                    "source_table": src_tbl,
                    "source_column": src_col,
                    "target_table": tgt_tbl,
                    "target_column": tgt_col,
                    "containment": round(containment, 6),
                    "join_match_count": join_match_count,
                    "join_match_ratio": round(join_match_ratio, 6),
                    "cardinality": cardinality,
                }
            )

    return discovered


def profile_workspace(workspace: str, base_dir: str | Path | None = None) -> dict[str, Any]:
    """Profile all ingested tables/columns and discover data-confirmed FK candidates."""
    workspace_db_path(workspace, base_dir=base_dir, must_exist=True)
    with closing(connect_rw(workspace, base_dir=base_dir)) as conn:
        with conn:
            table_count, col_count = _profile_tables_and_columns(conn)
            catalog = load_catalog(conn)
            families, stem_tags = _detect_term_families(conn, catalog)
            fk_candidates = _discover_foreign_keys(conn, catalog, stem_tags)

    return fit(
        {
            "ok": True,
            "workspace": workspace,
            "tables_profiled": table_count,
            "columns_profiled": col_count,
            "term_families": families,
            "fk_candidates": fk_candidates,
        },
        list_field="fk_candidates",
    )
