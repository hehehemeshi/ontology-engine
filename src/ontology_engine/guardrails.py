"""SQL normalization, validation gates, fanout checks, 3-tier metric provenance, and safe execution."""
from __future__ import annotations

from contextlib import closing
import difflib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from .budget import fit
from .store import (
    connect_readonly,
    inspect_sql,
    load_catalog,
    quote_ident,
    strip_sql_comments_and_literals,
)

SQL_KEYWORD_BEFORE_PAREN = frozenset(
    {
        "in",
        "and",
        "or",
        "not",
        "where",
        "on",
        "from",
        "join",
        "exists",
        "case",
        "when",
        "then",
        "else",
        "as",
        "having",
        "over",
        "filter",
        "values",
        "using",
    }
)
WHERE_END_KEYWORDS = frozenset(
    {"group", "having", "order", "limit", "union", "intersect", "except", "window"}
)
BINARY_OPS = frozenset({"=", "!=", "<>", "<=", ">=", "<", ">", "+", "-", "*", "/", "||"})

_TOKEN_RE = re.compile(
    r"""
    --[^\n]*                              | # line comment
    /\*[\s\S]*?\*/                        | # block comment
    '(?:''|[^'])*'                        | # single-quoted string
    "(?:""|[^"])*"                        | # double-quoted identifier
    !=|<>|<=|>=|\|\|                      | # multi-char operators
    [(),.;=<>+\-*/]                       | # single-char punctuation/operators
    [A-Za-z_][A-Za-z0-9_$]*               | # identifiers / keywords
    \d+(?:\.\d+)?                           # numeric literals
    """,
    re.VERBOSE,
)


def _tokenize_sql(sql: str) -> list[str]:
    tokens: list[str] = []
    for m in _TOKEN_RE.finditer(sql or ""):
        tok = m.group(0)
        if tok.startswith("--") or tok.startswith("/*"):
            continue
        tokens.append(tok)
    return tokens


def _format_tokens(tokens: list[str]) -> str:
    if not tokens:
        return ""
    out: list[str] = []
    prev_raw = ""
    prev_low = ""
    for raw in tokens:
        if raw == ";":
            continue
        if raw.startswith("'") or raw.startswith('"'):
            tok = raw
            low = raw
        else:
            tok = raw.lower()
            low = tok

        if not out:
            out.append(tok)
        elif tok in {",", ")", ".", ";"}:
            out.append(tok)
        elif prev_raw in {"(", "."}:
            out.append(tok)
        elif tok == "(":
            if prev_low in SQL_KEYWORD_BEFORE_PAREN or prev_low in BINARY_OPS or prev_low == ",":
                out.append(" " + tok)
            else:
                out.append(tok)
        elif tok in BINARY_OPS:
            # Handle unary minus after '(' or ',' or binary operator
            if tok == "-" and (prev_low in {"(", ","} or prev_low in BINARY_OPS or prev_low in SQL_KEYWORD_BEFORE_PAREN):
                out.append(" " + tok if prev_low not in {"("} else tok)
            elif tok == "*" and prev_raw == "(":
                out.append(tok)
            else:
                out.append(" " + tok)
        elif prev_low == "-" and len(out) >= 2 and out[-2].strip() in {"(", ",", "=", "<", ">", "where", "and", "or"}:
            out.append(tok)
        else:
            out.append(" " + tok)
        prev_raw = tok
        prev_low = low
    return "".join(out).strip()


def normalize_sql(sql: str) -> str:
    """Produce a deterministic, comment-free, case-normalized SQL string preserving literal casing."""
    tokens = _tokenize_sql(sql)
    while tokens and tokens[-1] == ";":
        tokens.pop()
    return _format_tokens(tokens)


def _strip_outer_parens(tokens: list[str]) -> list[str]:
    cur = list(tokens)
    while len(cur) >= 2 and cur[0] == "(" and cur[-1] == ")":
        depth = 0
        wraps_all = True
        for i, tok in enumerate(cur):
            if tok == "(":
                depth += 1
            elif tok == ")":
                depth -= 1
                if depth == 0 and i < len(cur) - 1:
                    wraps_all = False
                    break
        if wraps_all and depth == 0:
            cur = cur[1:-1]
        else:
            break
    return cur


def extract_where_predicates(sql: str) -> list[str]:
    """Extract normalized top-level ``AND`` conjuncts from all ``WHERE`` clauses in *sql*."""
    tokens = _tokenize_sql(sql)
    n = len(tokens)
    predicates: list[str] = []
    seen: set[str] = set()

    i = 0
    while i < n:
        if not (tokens[i].startswith("'") or tokens[i].startswith('"')) and tokens[i].lower() == "where":
            i += 1
            clause_tokens: list[str] = []
            depth = 0
            while i < n:
                tok = tokens[i]
                is_lit = tok.startswith("'") or tok.startswith('"')
                low = tok if is_lit else tok.lower()
                if tok == "(":
                    depth += 1
                elif tok == ")":
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0 and (tok == ";" or (not is_lit and low in WHERE_END_KEYWORDS)):
                    break
                clause_tokens.append(tok)
                i += 1

            # Split clause_tokens at depth-0 AND
            current: list[str] = []
            c_depth = 0
            for tok in clause_tokens:
                is_lit = tok.startswith("'") or tok.startswith('"')
                low = tok if is_lit else tok.lower()
                if tok == "(":
                    c_depth += 1
                elif tok == ")":
                    c_depth -= 1
                if c_depth == 0 and not is_lit and low == "and":
                    cleaned = _format_tokens(_strip_outer_parens(current))
                    if cleaned and cleaned not in seen:
                        seen.add(cleaned)
                        predicates.append(cleaned)
                    current = []
                else:
                    current.append(tok)
            cleaned = _format_tokens(_strip_outer_parens(current))
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                predicates.append(cleaned)
        else:
            i += 1

    return predicates


def _close_match_suggestions(error_msg: str, catalog: dict[str, dict[str, Any]]) -> list[str]:
    suggestions: list[str] = []
    all_tables = sorted(catalog.keys())
    all_cols = sorted({c for t in catalog.values() for c in t["columns"].keys()})

    m_tbl = re.search(r"no such table:\s*([^\s;]+)", error_msg, re.IGNORECASE)
    if m_tbl:
        bad_tbl = m_tbl.group(1).strip('"`[]')
        matches = difflib.get_close_matches(bad_tbl, all_tables, n=3, cutoff=0.4)
        if matches:
            suggestions.append(f"Did you mean table: {', '.join(matches)}?")

    m_col = re.search(r"no such column:\s*([^\s;]+)", error_msg, re.IGNORECASE)
    if m_col:
        raw_col = m_col.group(1).strip('"`[]')
        col_part = raw_col.split(".")[-1]
        matches = difflib.get_close_matches(col_part, all_cols, n=4, cutoff=0.4)
        if matches:
            suggestions.append(f"Did you mean column: {', '.join(matches)}?")

    return suggestions


def _outer_query_tokens(tokens: list[str]) -> list[str]:
    """Return tokens of the main outer SELECT (skipping leading WITH CTE definitions)."""
    if not tokens:
        return []
    first = tokens[0].lower()
    if first != "with":
        return tokens
    i = 1
    n = len(tokens)
    if i < n and tokens[i].lower() == "recursive":
        i += 1
    depth = 0
    while i < n:
        tok = tokens[i]
        is_lit = tok.startswith("'") or tok.startswith('"')
        low = tok if is_lit else tok.lower()
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        elif depth == 0 and not is_lit and low == "select":
            return tokens[i:]
        i += 1
    return tokens


def _check_join_fanout(
    sql: str,
    tables: set[str],
    columns_by_table: dict[str, set[str]],
    functions: set[str],
    catalog: dict[str, dict[str, Any]],
    relationships: list[dict[str, Any]],
) -> list[str]:
    if len(tables) < 2:
        return []

    tokens = _outer_query_tokens(_tokenize_sql(sql))
    if not tokens:
        return []

    # Inspect depth-0 outer query tokens (ignoring subqueries inside parens except inside agg functions)
    depth = 0
    outer_has_join = False
    physical_tables_in_outer_from: set[str] = set()
    has_non_distinct_agg = False
    agg_tables_referenced: set[str] = set()
    has_count_star = False
    alias_to_table: dict[str, str] = {}

    # Pass 1: collect table aliases and detect outer JOIN / comma-join
    n = len(tokens)
    i = 0
    in_from = False
    while i < n:
        tok = tokens[i]
        is_lit = tok.startswith("'") or tok.startswith('"')
        low = tok if is_lit else tok.lower()
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        elif depth == 0 and not is_lit:
            if low == "from":
                in_from = True
            elif low in {"where", "group", "having", "order", "limit", "union", "intersect", "except"}:
                in_from = False
            elif in_from and low == "join":
                outer_has_join = True
            elif in_from and tok == ",":
                outer_has_join = True

            if in_from and low in {"from", "join", ","} and i + 1 < n:
                nxt = tokens[i + 1].strip('"')
                if nxt != "(" and nxt in catalog:
                    physical_tables_in_outer_from.add(nxt)
                    alias_to_table[nxt.lower()] = nxt
                    if i + 2 < n:
                        cand = tokens[i + 2].strip('"')
                        cand_low = cand.lower()
                        if cand_low == "as" and i + 3 < n:
                            alias = tokens[i + 3].strip('"').lower()
                            alias_to_table[alias] = nxt
                        elif cand_low not in {
                            "on",
                            "using",
                            "where",
                            "join",
                            "inner",
                            "left",
                            "right",
                            "full",
                            "cross",
                            "group",
                            "order",
                            "having",
                            "limit",
                            ",",
                            ";",
                        }:
                            alias_to_table[cand_low] = nxt
        i += 1

    if not outer_has_join or len(physical_tables_in_outer_from) < 2:
        return []

    # Pass 2: check outer-query aggregates and which tables they read
    depth = 0
    i = 0
    while i < n:
        tok = tokens[i]
        is_lit = tok.startswith("'") or tok.startswith('"')
        low = tok if is_lit else tok.lower()
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        elif depth == 0 and not is_lit and low in {"sum", "avg", "count", "total"} and i + 1 < n and tokens[i + 1] == "(":
            # Scan inside this aggregate's parentheses
            j = i + 2
            agg_depth = 1
            inner: list[str] = []
            while j < n and agg_depth > 0:
                if tokens[j] == "(":
                    agg_depth += 1
                elif tokens[j] == ")":
                    agg_depth -= 1
                    if agg_depth == 0:
                        break
                inner.append(tokens[j])
                j += 1
            is_count_distinct = low == "count" and len(inner) >= 2 and inner[0].lower() == "distinct"
            if not is_count_distinct:
                has_non_distinct_agg = True
                if low == "count" and inner == ["*"]:
                    has_count_star = True
                # Identify referenced tables inside aggregate expression
                for k, itok in enumerate(inner):
                    if itok == "." and k > 0:
                        prefix = inner[k - 1].strip('"').lower()
                        phys = alias_to_table.get(prefix, prefix)
                        if phys in catalog:
                            agg_tables_referenced.add(phys)
                    elif k + 1 < len(inner) and inner[k + 1] == ".":
                        continue
                    elif not (itok.startswith("'") or itok.startswith('"')) and itok.lower() not in {
                        "distinct",
                        "case",
                        "when",
                        "then",
                        "else",
                        "end",
                        "and",
                        "or",
                        "not",
                        "null",
                        "is",
                        "as",
                    }:
                        col_cand = itok.strip('"')
                        for tbl in tables:
                            if col_cand in catalog.get(tbl, {}).get("columns", {}):
                                agg_tables_referenced.add(tbl)
            i = j
        i += 1

    if not has_non_distinct_agg:
        return []

    # Pass 3: extract explicit ON a.col = b.col join keys
    join_keys_by_table: dict[str, set[str]] = {}
    for k, tok in enumerate(tokens):
        if tok == "=" and k >= 3 and k + 3 < n:
            if tokens[k - 2] == "." and tokens[k + 2] == ".":
                t1 = alias_to_table.get(tokens[k - 3].strip('"').lower())
                c1 = tokens[k - 1].strip('"')
                t2 = alias_to_table.get(tokens[k + 1].strip('"').lower())
                c2 = tokens[k + 3].strip('"')
                if t1 and c1:
                    join_keys_by_table.setdefault(t1, set()).add(c1)
                if t2 and c2:
                    join_keys_by_table.setdefault(t2, set()).add(c2)

    # Also consult compiled relationships between tables in query
    non_unique_joined_tables: list[tuple[str, str]] = []
    for tbl, cols in join_keys_by_table.items():
        for col in sorted(cols):
            cinfo = catalog.get(tbl, {}).get("columns", {}).get(col)
            if cinfo and (not cinfo["is_unique"] or (cinfo["distinct_ratio"] is not None and cinfo["distinct_ratio"] < 1.0)):
                non_unique_joined_tables.append((tbl, col))

    if not non_unique_joined_tables:
        for rel in relationships:
            if rel["source_table"] in tables and rel["target_table"] in tables:
                scol = rel["source_column"]
                cinfo = catalog.get(rel["source_table"], {}).get("columns", {}).get(scol)
                if cinfo and (not cinfo["is_unique"] or (cinfo["distinct_ratio"] is not None and cinfo["distinct_ratio"] < 1.0)):
                    non_unique_joined_tables.append((rel["source_table"], scol))

    warnings: list[str] = []
    for nu_tbl, nu_col in non_unique_joined_tables:
        other_agg_tables = agg_tables_referenced - {nu_tbl}
        if has_count_star or other_agg_tables:
            target_desc = ", ".join(sorted(other_agg_tables)) if other_agg_tables else "COUNT(*)"
            warnings.append(
                f"Join fanout risk: {nu_tbl}.{nu_col} is non-unique while outer query aggregates {target_desc}. Pre-aggregate in a CTE/subquery or use COUNT(DISTINCT ...)."
            )

    return warnings


def validate_sql(
    workspace: str,
    sql: str,
    retrieved_tables: set[str] | list[str] | None = None,
    retrieved_metrics: set[str] | list[str] | None = None,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Validate SQL against read-only authorizer, retrieval scope, fanout, and ontology governance."""
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn:
        insp = inspect_sql(conn, sql)
        catalog = load_catalog(conn)
        if not insp.ok:
            suggestions = _close_match_suggestions(insp.error or "", catalog)
            return {
                "ok": False,
                "workspace": workspace,
                "blocked_reason": "sql_error",
                "error": insp.error,
                "denied_reasons": insp.denied_reasons,
                "suggestions": suggestions,
            }

        # Retrieval-scope gate
        if retrieved_tables is not None:
            allowed_set = set(retrieved_tables)
            unretrieved = sorted(insp.tables - allowed_set)
            if unretrieved:
                return {
                    "ok": False,
                    "workspace": workspace,
                    "blocked_reason": "unretrieved_tables",
                    "unretrieved_tables": unretrieved,
                    "message": (
                        f"Blocked: query references table(s) not yet retrieved in this session: "
                        f"{', '.join(unretrieved)}. Call search_ontology, get_term, or find_join_path first."
                    ),
                }

        terms = [dict(r) for r in conn.execute("SELECT * FROM _ont_terms")]
        rels = [dict(r) for r in conn.execute("SELECT * FROM _ont_relationships")]
        metrics = [dict(r) for r in conn.execute("SELECT * FROM _ont_metrics")]

    fanout_warnings = _check_join_fanout(
        insp.cleaned_sql, insp.tables, insp.columns_by_table, insp.functions, catalog, rels
    )

    draft_elements: list[dict[str, Any]] = []
    certified_touched = False

    for term in terms:
        t_tables = set(json.loads(term["tables_json"] or "[]"))
        if t_tables & insp.tables:
            if term["status"] == "draft":
                draft_elements.append(
                    {"kind": "term", "id": term["id"], "name": term["name"], "status": "draft"}
                )
            else:
                certified_touched = True

    for rel in rels:
        if rel["source_table"] in insp.tables and rel["target_table"] in insp.tables:
            if rel["status"] == "draft":
                draft_elements.append(
                    {"kind": "relationship", "id": rel["id"], "status": "draft"}
                )
            else:
                certified_touched = True

    norm_sql = normalize_sql(insp.cleaned_sql)
    sql_where = set(extract_where_predicates(insp.cleaned_sql))
    retrieved_metric_set = set(retrieved_metrics or [])

    executed_metrics: list[dict[str, Any]] = []
    referenced_metrics: list[dict[str, Any]] = []
    retrieved_only_metrics: list[dict[str, Any]] = []

    for met in metrics:
        m_norm = met["normalized_sql"]
        m_tables = set(json.loads(met["tables_json"] or "[]"))
        m_where = json.loads(met["where_clauses_json"] or "[]")
        entry = {"id": met["id"], "name": met["name"], "status": met["status"]}

        if m_norm and (norm_sql == m_norm or m_norm in norm_sql):
            executed_metrics.append(entry)
            if met["status"] == "draft":
                draft_elements.append({"kind": "metric", **entry})
            else:
                certified_touched = True
        elif m_tables and m_tables <= insp.tables and m_where and all(w in sql_where for w in m_where):
            referenced_metrics.append(entry)
            if met["status"] == "draft":
                draft_elements.append({"kind": "metric", **entry})
            else:
                certified_touched = True
        elif met["id"] in retrieved_metric_set:
            retrieved_only_metrics.append(entry)

    cert_status = "draft" if draft_elements else ("certified" if certified_touched else "unmapped")

    return {
        "ok": True,
        "workspace": workspace,
        "sql": insp.cleaned_sql,
        "tables": sorted(insp.tables),
        "fanout_warnings": fanout_warnings,
        "certification": {
            "status": cert_status,
            "has_draft_dependencies": bool(draft_elements),
            "draft_elements_used": draft_elements,
        },
        "metrics_provenance": {
            "executed": executed_metrics,
            "referenced": referenced_metrics,
            "retrieved": retrieved_only_metrics,
        },
        "query_plan": insp.query_plan,
    }


def _extract_literal_filters(sql: str) -> list[tuple[str | None, str, str, list[str]]]:
    """Extract simple literal WHERE filters: ``(table_or_alias, column, op, values)``."""
    filters: list[tuple[str | None, str, str, list[str]]] = []

    for m in re.finditer(
        r"""(?:([A-Za-z_][A-Za-z0-9_]*)\.)?"?([A-Za-z_][A-Za-z0-9_]*)"?\s*=\s*'((?:''|[^'])*)'""",
        sql,
    ):
        filters.append((m.group(1), m.group(2), "=", [m.group(3).replace("''", "'")]))

    for m in re.finditer(
        r"""(?:([A-Za-z_][A-Za-z0-9_]*)\.)?"?([A-Za-z_][A-Za-z0-9_]*)"?\s+LIKE\s+'((?:''|[^'])*)'""",
        sql,
        re.IGNORECASE,
    ):
        filters.append((m.group(1), m.group(2), "LIKE", [m.group(3).replace("''", "'")]))

    for m in re.finditer(
        r"""(?:([A-Za-z_][A-Za-z0-9_]*)\.)?"?([A-Za-z_][A-Za-z0-9_]*)"?\s+IN\s*\(([^)]+)\)""",
        sql,
        re.IGNORECASE,
    ):
        vals = [v.replace("''", "'") for v in re.findall(r"'((?:''|[^'])*)'", m.group(3))]
        if vals:
            filters.append((m.group(1), m.group(2), "IN", vals))

    return filters


def _probe_empty_filters(
    workspace: str,
    sql: str,
    tables: list[str],
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    filters = _extract_literal_filters(sql)
    if not filters:
        return []
    probes: list[dict[str, Any]] = []
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn_meta:
        catalog = load_catalog(conn_meta)

    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=False)) as conn:
        seen_cols: set[tuple[str, str]] = set()
        for alias, col, op, vals in filters:
            candidate_tables = (
                [alias] if alias and alias in catalog else [t for t in tables if col in catalog.get(t, {}).get("columns", {})]
            )
            for tbl in candidate_tables:
                if col not in catalog.get(tbl, {}).get("columns", {}) or (tbl, col) in seen_cols:
                    continue
                seen_cols.add((tbl, col))
                q_tbl = quote_ident(tbl)
                q_col = quote_ident(col)

                nocase_matches: list[Any] = []
                for v in vals[:5]:
                    rows = conn.execute(
                        f"SELECT DISTINCT {q_col} FROM {q_tbl} WHERE {q_col} IS NOT NULL AND {q_col} = ? COLLATE NOCASE LIMIT 5",
                        (v,),
                    ).fetchall()
                    nocase_matches.extend(r[0] for r in rows)

                top_vals = [
                    r[0]
                    for r in conn.execute(
                        f"SELECT DISTINCT {q_col} FROM {q_tbl} WHERE {q_col} IS NOT NULL ORDER BY {q_col} LIMIT 8"
                    ).fetchall()
                ]
                bounds = conn.execute(
                    f"SELECT MIN({q_col}) AS mn, MAX({q_col}) AS mx FROM {q_tbl} WHERE {q_col} IS NOT NULL"
                ).fetchone()

                probes.append(
                    {
                        "table": tbl,
                        "column": col,
                        "filter_op": op,
                        "filter_values": vals[:5],
                        "case_insensitive_matches": nocase_matches[:5],
                        "sample_stored_values": top_vals,
                        "min_value": bounds["mn"] if bounds else None,
                        "max_value": bounds["mx"] if bounds else None,
                    }
                )
    return probes


def run_sql(
    workspace: str,
    sql: str,
    allow_warnings: bool = False,
    limit: int = 100,
    retrieved_tables: set[str] | list[str] | None = None,
    retrieved_metrics: set[str] | list[str] | None = None,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Execute a read-only SQL query through all validation, fanout, and 0-row probe gates."""
    capped_limit = max(1, min(int(limit), 200))
    validation = validate_sql(
        workspace,
        sql,
        retrieved_tables=retrieved_tables,
        retrieved_metrics=retrieved_metrics,
        base_dir=base_dir,
    )
    if not validation["ok"]:
        return validation

    if validation["fanout_warnings"] and not allow_warnings:
        return {
            "ok": False,
            "workspace": workspace,
            "blocked_reason": "fanout_warning",
            "warnings": validation["fanout_warnings"],
            "message": "Query blocked due to join fanout risk. Pre-aggregate in a CTE/subquery or re-run with allow_warnings=True.",
        }

    cleaned_sql = validation["sql"]
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=False)) as conn:
        cur = conn.execute(cleaned_sql)
        raw_cols = [desc[0] for desc in (cur.description or [])]
        columns: list[str] = []
        seen_col_names: dict[str, int] = {}
        for col in raw_cols:
            count = seen_col_names.get(col, 0) + 1
            seen_col_names[col] = count
            columns.append(col if count == 1 else f"{col}_{count}")

        fetched = cur.fetchmany(capped_limit + 1)

    row_limit_truncated = len(fetched) > capped_limit
    rows_slice = fetched[:capped_limit]

    if len(rows_slice) == 0 and not allow_warnings:
        skeleton = strip_sql_comments_and_literals(cleaned_sql).upper()
        if re.search(r"\bWHERE\b", skeleton):
            probes = _probe_empty_filters(workspace, cleaned_sql, validation["tables"], base_dir=base_dir)
            if probes:
                return {
                    "ok": False,
                    "workspace": workspace,
                    "blocked_reason": "empty_result_probe",
                    "sql": cleaned_sql,
                    "filter_probes": probes,
                    "message": "Query returned 0 rows. Inspect filter_probes for actual stored values or pass allow_warnings=True.",
                }

    formatted_rows: list[dict[str, Any]] = []
    for row in rows_slice:
        item: dict[str, Any] = {}
        for idx, cname in enumerate(columns):
            val = row[idx]
            if isinstance(val, str) and len(val) > 200:
                val = val[:197] + "..."
            item[cname] = val
        formatted_rows.append(item)

    return fit(
        {
            "ok": True,
            "workspace": workspace,
            "sql": cleaned_sql,
            "columns": columns,
            "rows": formatted_rows,
            "row_count": len(formatted_rows),
            "row_limit": capped_limit,
            "row_limit_truncated": row_limit_truncated,
            "fanout_warnings": validation["fanout_warnings"],
            "certification": validation["certification"],
            "metrics_provenance": validation["metrics_provenance"],
        },
        list_field="rows",
    )
