"""Deterministic column profiler, term-family detector, and multi-evidence FK verifier."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from .budget import fit
from .diagnostics import compute_fk_confidence, run_join_diagnostics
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
FK_SUFFIXES = ("_id", "_no", "_code", "_key", "_num", "_number", "_cd")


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
    key_names = {"id", "code", "no", "key", "num", "cd", "number"}
    valid_tgt_cols = key_names | {
        f"{b}_{suf}" for b in bases for suf in key_names
    }
    if src_col in {f"{b}_{suf}" for b in bases for suf in key_names} and tgt_col in valid_tgt_cols:
        return True
    for suf in ("_id", "_no", "_code", "_key", "_number", "_cd"):
        if src_col.endswith(suf) and tgt_col.endswith(suf):
            src_prefix = src_col[: -len(suf)]
            tgt_prefix = tgt_col[: -len(suf)]
            if src_prefix and _singularize(src_prefix) == _singularize(tgt_prefix):
                return True
    return False


def _strong_entity_fk_name_match(
    src_col: str, tgt_table: str, tgt_col: str, tgt_stem: str, tgt_is_key: bool
) -> bool:
    """Strict key-name match used when rescuing broken FKs without explicit SQL priors."""
    if not tgt_is_key or src_col == "id":
        return False
    if not src_col.endswith(FK_SUFFIXES):
        return False
    return _explicit_fk_name_match(src_col, tgt_table, tgt_col, tgt_stem)


def _should_accept_reverse_sql_join(
    src_info: dict[str, Any],
    tgt_info: dict[str, Any],
    src_row_count: int,
    tgt_row_count: int,
    tgt_is_pk_hint: bool,
) -> bool:
    """Decide whether a reversed ``sql_join`` (tgt = src) validly points from child src -> parent tgt."""
    src_is_unique = bool(src_info.get("is_unique") or src_info.get("is_key_candidate"))
    tgt_is_key = bool(tgt_info.get("is_key_candidate") or tgt_info.get("is_unique") or tgt_is_pk_hint)
    if tgt_is_key and not src_is_unique:
        return True
    if tgt_is_key and src_is_unique and src_row_count >= tgt_row_count:
        return True
    if not src_is_unique and src_row_count >= tgt_row_count:
        return True
    return False


def _load_prior_context(
    conn: sqlite3.Connection,
    catalog: dict[str, dict[str, Any]],
    *,
    use_priors: bool,
) -> tuple[dict[tuple[str, str, str, str], dict[str, Any]], set[tuple[str, str]]]:
    if not use_priors:
        return {}, set()

    pk_hints: set[tuple[str, str]] = set()
    try:
        for r in conn.execute("SELECT table_name, column_name FROM _prior_columns WHERE is_pk_hint = 1"):
            pk_hints.add((r["table_name"], r["column_name"]))
    except sqlite3.OperationalError:
        pass

    prior_rows: list[dict[str, Any]] = []
    try:
        prior_rows = [dict(r) for r in conn.execute("SELECT * FROM _prior_relationships")]
    except sqlite3.OperationalError:
        return {}, pk_hints

    direct_keys = {
        (r["source_table"], r["source_column"], r["target_table"], r["target_column"]): r["prior_kind"]
        for r in prior_rows
        if r["prior_kind"] in ("ddl_fk", "dictionary_fk")
    }

    priors: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    def _merge(
        key: tuple[str, str, str, str],
        kind: str,
        freq: int,
        extra_pairs: list[tuple[str, str]],
        cname: str,
    ) -> None:
        entry = priors.setdefault(
            key,
            {
                "kinds": set(),
                "sql_join_freq": 0,
                "has_ddl_or_dict": False,
                "extra_pairs": [],
                "constraint_names": [],
            },
        )
        entry["kinds"].add(kind)
        if kind in ("ddl_fk", "dictionary_fk"):
            entry["has_ddl_or_dict"] = True
        if kind == "sql_join":
            entry["sql_join_freq"] += max(1, int(freq or 1))
        for p in extra_pairs:
            if p not in entry["extra_pairs"]:
                entry["extra_pairs"].append(p)
        if cname and cname not in entry["constraint_names"]:
            entry["constraint_names"].append(cname)

    for row in prior_rows:
        st, sc, tt, tc = (
            row["source_table"],
            row["source_column"],
            row["target_table"],
            row["target_column"],
        )
        if st not in catalog or tt not in catalog:
            continue
        if sc not in catalog[st]["columns"] or tc not in catalog[tt]["columns"]:
            continue
        kind = row["prior_kind"]
        freq = int(row.get("frequency") or 1)
        raw_extra = json.loads(row.get("extra_join_pairs_json") or "[]")
        extra = [(str(p[0]), str(p[1])) for p in raw_extra if isinstance(p, (list, tuple)) and len(p) == 2]
        cname = str(row.get("constraint_name") or "")

        if kind in ("ddl_fk", "dictionary_fk"):
            _merge((st, sc, tt, tc), kind, freq, extra, cname)
            continue

        # sql_join: check forward vs reverse direction using catalog statistics so View JOIN order
        # (e.g. FROM dim JOIN fact ON dim.id = fact.fk_id) maps cleanly to child -> parent!
        s_info = catalog[st]["columns"][sc]
        t_info = catalog[tt]["columns"][tc]
        s_rows = int(catalog[st]["row_count"] or 0)
        t_rows = int(catalog[tt]["row_count"] or 0)
        t_pk = (tt, tc) in pk_hints
        s_pk = (st, sc) in pk_hints

        fwd_ok = (st, sc, tt, tc) in direct_keys or _should_accept_reverse_sql_join(
            s_info, t_info, s_rows, t_rows, t_pk
        )
        rev_ok = (tt, tc, st, sc) in direct_keys or _should_accept_reverse_sql_join(
            t_info, s_info, t_rows, s_rows, s_pk
        )

        if fwd_ok and not (rev_ok and not t_info.get("is_key_candidate") and s_info.get("is_unique")):
            _merge((st, sc, tt, tc), kind, freq, extra, cname)
        elif rev_ok:
            swapped = [(b, a) for a, b in extra]
            _merge((tt, tc, st, sc), kind, freq, swapped, cname)
        else:
            _merge((st, sc, tt, tc), kind, freq, extra, cname)

    return priors, pk_hints


def _compute_overlap_metrics(
    conn: sqlite3.Connection,
    src_tbl: str,
    src_col: str,
    tgt_tbl: str,
    tgt_col: str,
    src_distinct: int,
    src_non_null: int,
) -> tuple[float, int, float, float]:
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
    containment = intersect_count / src_distinct if src_distinct > 0 else 0.0
    if intersect_count <= 0:
        return round(containment, 6), 0, 0.0, 1.0

    matched_src_rows = int(
        conn.execute(
            f"""SELECT COUNT(*) FROM {q_src_tbl} AS s
                WHERE s.{q_src_col} IS NOT NULL
                  AND EXISTS (SELECT 1 FROM {q_tgt_tbl} AS t WHERE s.{q_src_col} = t.{q_tgt_col})"""
        ).fetchone()[0]
    )
    join_match_count = int(
        conn.execute(
            f"""SELECT COUNT(*) FROM {q_src_tbl} AS s
                JOIN {q_tgt_tbl} AS t ON s.{q_src_col} = t.{q_tgt_col}"""
        ).fetchone()[0]
    )
    m_raw = (matched_src_rows / src_non_null) if src_non_null > 0 else 0.0
    f_raw = (join_match_count / matched_src_rows) if matched_src_rows > 0 else 1.0
    return round(containment, 6), join_match_count, round(m_raw, 6), round(f_raw, 6)


def _format_evidence_summary(
    *,
    c_raw: float,
    m_raw: float,
    f_raw: float,
    prior_meta: dict[str, Any] | None,
    explicit_name: bool,
    repair_strategy: str | None = None,
    repaired_c: float | None = None,
) -> str:
    parts = [f"C={c_raw:.0%}", f"M={m_raw:.0%}", f"F={f_raw:.2f}x"]
    if prior_meta:
        kinds = sorted(prior_meta["kinds"])
        if "ddl_fk" in kinds:
            parts.append("prior:ddl_fk")
        if "dictionary_fk" in kinds:
            parts.append("prior:dictionary_fk")
        if prior_meta["sql_join_freq"] > 0:
            parts.append(f"prior:sql_join({prior_meta['sql_join_freq']}x)")
    if explicit_name:
        parts.append("name_match")
    if repair_strategy and repaired_c is not None:
        parts.append(f"repair:{repair_strategy}->{repaired_c:.0%}")
    return ", ".join(parts)


def _insert_decision(
    conn: sqlite3.Connection,
    *,
    src_tbl: str,
    src_col: str,
    tgt_tbl: str,
    tgt_col: str,
    decision: str,
    confidence: float,
    containment: float | None,
    join_match_count: int | None,
    join_match_ratio: float | None,
    cardinality: str | None,
    prior_meta: dict[str, Any] | None,
    evidence_summary: str,
    rejection_or_issue_code: str | None = None,
    repair_strategy: str | None = None,
    repair_sql_hint: str | None = None,
    repaired_containment: float | None = None,
    repaired_join_ratio: float | None = None,
    sample_matches: list[str] | None = None,
    sample_orphans: list[str] | None = None,
) -> dict[str, Any]:
    prior_kinds = sorted(prior_meta["kinds"]) if prior_meta else []
    prior_freq = int(prior_meta["sql_join_freq"]) if prior_meta else 0
    conn.execute(
        """INSERT OR REPLACE INTO _catalog_fk_decisions
           (source_table, source_column, target_table, target_column,
            decision, confidence, containment, join_match_count, join_match_ratio,
            cardinality, prior_kinds_json, prior_frequency, evidence_summary,
            rejection_or_issue_code, repair_strategy, repair_sql_hint,
            repaired_containment, repaired_join_ratio, sample_matches_json, sample_orphans_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            src_tbl,
            src_col,
            tgt_tbl,
            tgt_col,
            decision,
            round(float(confidence), 4),
            containment,
            join_match_count,
            join_match_ratio,
            cardinality,
            json.dumps(prior_kinds),
            prior_freq,
            evidence_summary,
            rejection_or_issue_code,
            repair_strategy,
            repair_sql_hint,
            repaired_containment,
            repaired_join_ratio,
            json.dumps(sample_matches or [], ensure_ascii=False),
            json.dumps(sample_orphans or [], ensure_ascii=False),
        ),
    )
    return {
        "source_table": src_tbl,
        "source_column": src_col,
        "target_table": tgt_tbl,
        "target_column": tgt_col,
        "decision": decision,
        "confidence": round(float(confidence), 4),
        "containment": containment,
        "join_match_count": join_match_count,
        "join_match_ratio": join_match_ratio,
        "cardinality": cardinality,
        "prior_kinds": prior_kinds,
        "prior_frequency": prior_freq,
        "evidence_summary": evidence_summary,
        "rejection_or_issue_code": rejection_or_issue_code,
        "repair_strategy": repair_strategy,
        "repair_sql_hint": repair_sql_hint,
        "repaired_containment": repaired_containment,
        "repaired_join_ratio": repaired_join_ratio,
    }


def _discover_foreign_keys(
    conn: sqlite3.Connection,
    catalog: dict[str, dict[str, Any]],
    stem_tags: dict[str, tuple[str, str]],
    *,
    use_priors: bool = True,
    enable_diagnostics: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    conn.execute("DELETE FROM _catalog_fk_candidates")
    try:
        conn.execute("DELETE FROM _catalog_fk_decisions")
    except sqlite3.OperationalError:
        pass

    priors, pk_hints = _load_prior_context(conn, catalog, use_priors=use_priors)

    target_cols: list[tuple[str, str, dict[str, Any]]] = []
    source_cols: list[tuple[str, str, dict[str, Any]]] = []

    for tbl, t_info in sorted(catalog.items()):
        for cname, c_info in t_info["columns"].items():
            if c_info["non_null_count"] <= 0 or c_info["distinct_count"] <= 0:
                continue
            source_cols.append((tbl, cname, c_info))
            is_tgt_key = bool(c_info["is_key_candidate"] or c_info["is_unique"] or (tbl, cname) in pk_hints)
            if is_tgt_key:
                target_cols.append((tbl, cname, c_info))

    # Stage 1: Build candidate pair set = Stream 1 (compatible key targets) U Stream 2 (Prior/Strong-Key Rescue)
    candidate_pairs: list[tuple[str, str, str, str]] = []
    seen_pairs: set[tuple[str, str, str, str]] = set()

    for src_tbl, src_col, src_info in source_cols:
        src_tgroup = _type_group(src_info["sqlite_type"])
        for tgt_tbl, tgt_col, tgt_info in target_cols:
            if src_tbl == tgt_tbl and src_col == tgt_col:
                continue
            tgt_tgroup = _type_group(tgt_info["sqlite_type"])
            tgt_stem, _ = stem_tags[tgt_tbl]
            tgt_is_key = bool(tgt_info["is_key_candidate"] or tgt_info["is_unique"] or (tgt_tbl, tgt_col) in pk_hints)
            strong_name = enable_diagnostics and _strong_entity_fk_name_match(
                src_col, tgt_tbl, tgt_col, tgt_stem, tgt_is_key
            )
            if src_tgroup == tgt_tgroup or strong_name:
                pair = (src_tbl, src_col, tgt_tbl, tgt_col)
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    candidate_pairs.append(pair)

    for pair in sorted(priors):
        st, sc, tt, tc = pair
        if st == tt and sc == tc:
            continue
        if st not in catalog or tt not in catalog:
            continue
        if sc not in catalog[st]["columns"] or tc not in catalog[tt]["columns"]:
            continue
        if catalog[st]["columns"][sc]["non_null_count"] <= 0 or catalog[tt]["columns"][tc]["non_null_count"] <= 0:
            continue
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            candidate_pairs.append(pair)

    discovered: list[dict[str, Any]] = []
    needs_repair_list: list[dict[str, Any]] = []
    rejected_list: list[dict[str, Any]] = []

    for src_tbl, src_col, tgt_tbl, tgt_col in candidate_pairs:
        src_info = catalog[src_tbl]["columns"][src_col]
        tgt_info = catalog[tgt_tbl]["columns"][tgt_col]
        src_stem, src_tag = stem_tags[src_tbl]
        tgt_stem, tgt_tag = stem_tags[tgt_tbl]
        src_family = catalog[src_tbl].get("term_family")
        tgt_family = catalog[tgt_tbl].get("term_family")
        src_tgroup = _type_group(src_info["sqlite_type"])
        tgt_tgroup = _type_group(tgt_info["sqlite_type"])
        same_tgroup = src_tgroup == tgt_tgroup
        tgt_is_key = bool(tgt_info["is_key_candidate"] or tgt_info["is_unique"] or (tgt_tbl, tgt_col) in pk_hints)

        prior_meta = priors.get((src_tbl, src_col, tgt_tbl, tgt_col))
        has_prior = prior_meta is not None
        explicit_name = _explicit_fk_name_match(src_col, tgt_tbl, tgt_col, tgt_stem)
        strong_name = _strong_entity_fk_name_match(src_col, tgt_tbl, tgt_col, tgt_stem, tgt_is_key)

        # Stage 2: Fast-path structural guards
        cross_copy = bool(
            (src_tag and tgt_tag and src_tag != tgt_tag)
            or (src_tbl != tgt_tbl and src_family and tgt_family and src_family == tgt_family)
        )
        is_tiny_domain = (
            tgt_info["distinct_count"] <= 1
            or src_info["distinct_count"] <= 1
            or (tgt_info["sqlite_type"] == "TEXT" and tgt_info["distinct_count"] <= 3)
        )
        is_short_int = _is_dense_short_int(src_info) or _is_dense_short_int(tgt_info)

        if cross_copy:
            if same_tgroup:
                c_probe, jcnt_probe, m_probe, _ = _compute_overlap_metrics(
                    conn, src_tbl, src_col, tgt_tbl, tgt_col,
                    src_info["distinct_count"], src_info["non_null_count"],
                )
                if c_probe >= 0.50 or has_prior:
                    rejected_list.append(
                        _insert_decision(
                            conn,
                            src_tbl=src_tbl,
                            src_col=src_col,
                            tgt_tbl=tgt_tbl,
                            tgt_col=tgt_col,
                            decision="rejected",
                            confidence=0.0,
                            containment=c_probe,
                            join_match_count=jcnt_probe,
                            join_match_ratio=m_probe,
                            cardinality=None,
                            prior_meta=prior_meta,
                            evidence_summary=f"Rejected by cross_copy_guard ({src_tag or src_family} vs {tgt_tag or tgt_family}, C={c_probe:.0%}).",
                            rejection_or_issue_code="cross_copy_guard",
                        )
                    )
            continue

        if (is_tiny_domain or is_short_int) and not explicit_name and not has_prior:
            if same_tgroup:
                c_probe, jcnt_probe, m_probe, _ = _compute_overlap_metrics(
                    conn, src_tbl, src_col, tgt_tbl, tgt_col,
                    src_info["distinct_count"], src_info["non_null_count"],
                )
                if c_probe >= 0.50:
                    code = "dense_short_int_guard" if is_short_int else "tiny_domain_guard"
                    rejected_list.append(
                        _insert_decision(
                            conn,
                            src_tbl=src_tbl,
                            src_col=src_col,
                            tgt_tbl=tgt_tbl,
                            tgt_col=tgt_col,
                            decision="rejected",
                            confidence=0.0,
                            containment=c_probe,
                            join_match_count=jcnt_probe,
                            join_match_ratio=m_probe,
                            cardinality=None,
                            prior_meta=prior_meta,
                            evidence_summary=f"Rejected by {code} (no explicit name/prior, C={c_probe:.0%}).",
                            rejection_or_issue_code=code,
                        )
                    )
            continue

        # Stage 3: Strict typed overlap metrics (prevent SQLite TEXT=INT implicit coercion)
        if same_tgroup:
            c_raw, join_match_count, m_raw, f_raw = _compute_overlap_metrics(
                conn,
                src_tbl,
                src_col,
                tgt_tbl,
                tgt_col,
                src_info["distinct_count"],
                src_info["non_null_count"],
            )
        else:
            c_raw, join_match_count, m_raw, f_raw = 0.0, 0, 0.0, 1.0

        cardinality = "one_to_one" if src_info["is_unique"] else "many_to_one"

        # Stage 4 Branch A: Data-confirmed clean join
        if same_tgroup and c_raw >= 0.80 and join_match_count > 0 and f_raw <= 1.000001:
            conf = compute_fk_confidence(
                c_raw,
                m_raw,
                has_ddl_or_dict=bool(prior_meta and prior_meta["has_ddl_or_dict"]),
                sql_join_freq=int(prior_meta["sql_join_freq"]) if prior_meta else 0,
                explicit_name_match=explicit_name,
            )
            ev = _format_evidence_summary(
                c_raw=c_raw,
                m_raw=m_raw,
                f_raw=f_raw,
                prior_meta=prior_meta,
                explicit_name=explicit_name,
            )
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
                    c_raw,
                    join_match_count,
                    m_raw,
                    cardinality,
                ),
            )
            _insert_decision(
                conn,
                src_tbl=src_tbl,
                src_col=src_col,
                tgt_tbl=tgt_tbl,
                tgt_col=tgt_col,
                decision="selected",
                confidence=conf,
                containment=c_raw,
                join_match_count=join_match_count,
                join_match_ratio=m_raw,
                cardinality=cardinality,
                prior_meta=prior_meta,
                evidence_summary=ev,
            )
            discovered.append(
                {
                    "source_table": src_tbl,
                    "source_column": src_col,
                    "target_table": tgt_tbl,
                    "target_column": tgt_col,
                    "containment": c_raw,
                    "join_match_count": join_match_count,
                    "join_match_ratio": m_raw,
                    "cardinality": cardinality,
                    "confidence": conf,
                    "evidence_summary": ev,
                }
            )
            continue

        # Stage 4 Branch B: Prior or strong-entity-key mismatch -> run 5-probe join diagnostics
        should_diagnose = enable_diagnostics and (
            has_prior
            or (strong_name and (not same_tgroup or f_raw > 1.000001 or c_raw < 0.80))
        )
        if should_diagnose:
            diag = run_join_diagnostics(
                conn,
                src_tbl,
                src_col,
                tgt_tbl,
                tgt_col,
                c_raw=c_raw,
                m_raw=m_raw,
                f_raw=f_raw,
                src_distinct_count=src_info["distinct_count"],
                src_non_null=src_info["non_null_count"],
                src_cols=set(catalog[src_tbl]["columns"].keys()),
                tgt_cols=set(catalog[tgt_tbl]["columns"].keys()),
                extra_join_pairs=prior_meta["extra_pairs"] if prior_meta else None,
            )
            if diag["strategy"] != "no_auto_repair_found":
                rep_c = float(diag["repaired_containment"])
                rep_m = float(diag["repaired_join_ratio"])
                raw_rep_conf = compute_fk_confidence(
                    rep_c,
                    rep_m,
                    has_ddl_or_dict=bool(prior_meta and prior_meta["has_ddl_or_dict"]),
                    sql_join_freq=int(prior_meta["sql_join_freq"]) if prior_meta else 0,
                    explicit_name_match=explicit_name,
                )
                rep_conf = round(min(0.89, raw_rep_conf * 0.90), 4)
                ev = _format_evidence_summary(
                    c_raw=c_raw,
                    m_raw=m_raw,
                    f_raw=f_raw,
                    prior_meta=prior_meta,
                    explicit_name=explicit_name,
                    repair_strategy=diag["strategy"],
                    repaired_c=rep_c,
                )
                needs_repair_list.append(
                    _insert_decision(
                        conn,
                        src_tbl=src_tbl,
                        src_col=src_col,
                        tgt_tbl=tgt_tbl,
                        tgt_col=tgt_col,
                        decision="needs_repair",
                        confidence=rep_conf,
                        containment=c_raw,
                        join_match_count=join_match_count,
                        join_match_ratio=m_raw,
                        cardinality=cardinality,
                        prior_meta=prior_meta,
                        evidence_summary=ev,
                        rejection_or_issue_code=diag["issue_code"],
                        repair_strategy=diag["strategy"],
                        repair_sql_hint=diag["repair_sql_hint"],
                        repaired_containment=rep_c,
                        repaired_join_ratio=rep_m,
                        sample_matches=diag["sample_matches"],
                        sample_orphans=diag["sample_orphans"],
                    )
                )
                continue

            # Even if no T1..T5 auto-repair passed, record partial/unrepaired DDL or Dict FKs cleanly
            if has_prior and c_raw > 0.0:
                ev = _format_evidence_summary(
                    c_raw=c_raw,
                    m_raw=m_raw,
                    f_raw=f_raw,
                    prior_meta=prior_meta,
                    explicit_name=explicit_name,
                )
                needs_repair_list.append(
                    _insert_decision(
                        conn,
                        src_tbl=src_tbl,
                        src_col=src_col,
                        tgt_tbl=tgt_tbl,
                        tgt_col=tgt_col,
                        decision="needs_repair",
                        confidence=round(0.45 * c_raw, 4),
                        containment=c_raw,
                        join_match_count=join_match_count,
                        join_match_ratio=m_raw,
                        cardinality=cardinality,
                        prior_meta=prior_meta,
                        evidence_summary=ev,
                        rejection_or_issue_code="unrepaired_partial_join",
                        repair_strategy="no_auto_repair_found",
                        repair_sql_hint=None,
                        repaired_containment=c_raw,
                        repaired_join_ratio=m_raw,
                        sample_matches=diag["sample_matches"],
                        sample_orphans=diag["sample_orphans"],
                    )
                )
                continue

        # Stage 4 Branch C: Rejected (log plausible overlaps or rejected priors)
        if has_prior or (same_tgroup and c_raw >= 0.25) or f_raw > 1.000001:
            reason = (
                "fanout_without_composite_key"
                if f_raw > 1.000001
                else ("type_mismatch_no_diagnostics" if not same_tgroup else "low_containment_no_prior")
            )
            rejected_list.append(
                _insert_decision(
                    conn,
                    src_tbl=src_tbl,
                    src_col=src_col,
                    tgt_tbl=tgt_tbl,
                    tgt_col=tgt_col,
                    decision="rejected",
                    confidence=round(0.20 * c_raw, 4),
                    containment=c_raw,
                    join_match_count=join_match_count,
                    join_match_ratio=m_raw,
                    cardinality=cardinality,
                    prior_meta=prior_meta,
                    evidence_summary=_format_evidence_summary(
                        c_raw=c_raw,
                        m_raw=m_raw,
                        f_raw=f_raw,
                        prior_meta=prior_meta,
                        explicit_name=explicit_name,
                    ),
                    rejection_or_issue_code=reason,
                )
            )

    return discovered, needs_repair_list, rejected_list


def profile_workspace(
    workspace: str,
    base_dir: str | Path | None = None,
    *,
    use_priors: bool = True,
    enable_diagnostics: bool = True,
) -> dict[str, Any]:
    """Profile all ingested tables/columns and discover data-confirmed FK candidates."""
    workspace_db_path(workspace, base_dir=base_dir, must_exist=True)
    with closing(connect_rw(workspace, base_dir=base_dir)) as conn:
        with conn:
            table_count, col_count = _profile_tables_and_columns(conn)
            catalog = load_catalog(conn)
            families, stem_tags = _detect_term_families(conn, catalog)
            fk_candidates, fk_needs_repair, fk_rejected = _discover_foreign_keys(
                conn,
                catalog,
                stem_tags,
                use_priors=use_priors,
                enable_diagnostics=enable_diagnostics,
            )

    return fit(
        {
            "ok": True,
            "workspace": workspace,
            "tables_profiled": table_count,
            "columns_profiled": col_count,
            "term_families": families,
            "use_priors": use_priors,
            "enable_diagnostics": enable_diagnostics,
            "fk_selected": len(fk_candidates),
            "fk_needs_repair": len(fk_needs_repair),
            "fk_rejected_logged": len(fk_rejected),
            "fk_candidates": fk_candidates,
            "diagnostics_queue": fk_needs_repair,
        },
        list_field="fk_candidates",
    )
