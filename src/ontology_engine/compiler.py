"""Draft ontology scaffolding, atomic compilation, and OSSIE export."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

from . import miniyaml

from .guardrails import extract_where_predicates, normalize_sql
from .schema import (
    AttributeSpec,
    MetricSpec,
    OntologyDocument,
    OntologyValidationError,
    RelationshipSpec,
    TermSpec,
    VALID_ROLES,
    ontology_to_dict,
    parse_ontology_yaml,
)
from .store import (
    SecurityBoundaryError,
    assert_safe_path,
    connect_readonly,
    connect_rw,
    inspect_sql,
    load_catalog,
    quote_ident,
    workspace_db_path,
)

_assert_safe_path = assert_safe_path


def _humanize_name(name: str) -> str:
    return name.replace("_", " ").strip().title() if "_" in name else name


def _infer_attribute_role(
    col_name: str, col_info: dict[str, Any], fk_sources: set[tuple[str, str]], table_name: str
) -> str:
    if (table_name, col_name) in fk_sources:
        return "foreign_key"
    if col_info["is_unique"] and (
        col_name == "id" or col_name.endswith("_id") or col_info["ordinal_position"] == 1
    ):
        return "primary_key"
    if col_info["is_unique"] and col_info["sqlite_type"] == "INTEGER":
        return "primary_key"
    low = col_name.lower()
    if col_info.get("date_format") or low in {"date", "timestamp", "created_at", "updated_at"} or low.endswith(
        ("_date", "_at", "_time", "_timestamp")
    ):
        return "timestamp"
    if col_info["sqlite_type"] in ("INTEGER", "REAL") and not low.endswith("_id") and low != "id":
        return "measure"
    return "dimension"


def scaffold_ontology(
    workspace: str, yaml_path: str | Path, base_dir: str | Path | None = None
) -> dict[str, Any]:
    """Generate or non-destructively merge a draft `ontology.yaml` from catalog metadata."""
    out_path = _assert_safe_path(yaml_path)
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn:
        catalog = load_catalog(conn)
        if not catalog:
            raise ValueError(f"Workspace {workspace!r} has no catalog tables; ingest data first.")
        fk_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM _catalog_fk_candidates ORDER BY source_table, source_column, target_table, target_column"
            )
        ]
        prior_tables: dict[str, dict[str, Any]] = {}
        prior_cols: dict[tuple[str, str], dict[str, Any]] = {}
        decision_map: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        needs_repair_rows: list[dict[str, Any]] = []
        prior_rel_summary: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        try:
            for r in conn.execute("SELECT * FROM _prior_tables"):
                prior_tables[r["table_name"]] = dict(r)
            for r in conn.execute("SELECT * FROM _prior_columns"):
                prior_cols[(r["table_name"], r["column_name"])] = dict(r)
            for r in conn.execute("SELECT * FROM _catalog_fk_decisions"):
                d = dict(r)
                k = (d["source_table"], d["source_column"], d["target_table"], d["target_column"])
                decision_map[k] = d
                if d["decision"] == "needs_repair":
                    needs_repair_rows.append(d)
            for r in conn.execute("SELECT * FROM _prior_relationships"):
                k = (r["source_table"], r["source_column"], r["target_table"], r["target_column"])
                cur = prior_rel_summary.setdefault(k, {"sql_join_freq": 0, "has_ddl_or_dict": False})
                if r["prior_kind"] == "sql_join":
                    cur["sql_join_freq"] += int(r["frequency"] or 1)
                elif r["prior_kind"] in ("ddl_fk", "dictionary_fk"):
                    cur["has_ddl_or_dict"] = True
        except sqlite3.OperationalError:
            pass

    existing_doc: OntologyDocument | None = None
    if out_path.is_file():
        existing_doc = parse_ontology_yaml(out_path)

    terms: list[TermSpec] = list(existing_doc.terms) if existing_doc else []
    attributes: list[AttributeSpec] = list(existing_doc.attributes) if existing_doc else []
    relationships: list[RelationshipSpec] = list(existing_doc.relationships) if existing_doc else []
    metrics: list[MetricSpec] = list(existing_doc.metrics) if existing_doc else []

    existing_term_ids = {t.id for t in terms}
    existing_term_names = {t.name for t in terms}
    covered_tables = {tbl for t in terms for tbl in t.tables}
    existing_attr_keys = {(a.table, a.column) for a in attributes}
    existing_attr_ids = {a.id for a in attributes}
    existing_rel_keys = {
        (r.source_table, r.source_column, r.target_table, r.target_column) for r in relationships
    }
    existing_rel_ids = {r.id for r in relationships}

    # Group new tables by term_family when present
    new_family_groups: dict[str, list[str]] = {}
    new_singletons: list[str] = []
    for tbl, t_info in sorted(catalog.items()):
        if tbl in covered_tables:
            continue
        fam = t_info.get("term_family")
        if fam:
            # Check if an existing draft term already owns this family
            matched_draft_term = next(
                (t for t in terms if t.term_family == fam and t.status == "draft"), None
            )
            if matched_draft_term is not None:
                matched_draft_term.tables.append(tbl)
                covered_tables.add(tbl)
                continue
            new_family_groups.setdefault(fam, []).append(tbl)
        else:
            new_singletons.append(tbl)

    added_terms = 0
    for fam, tbls in sorted(new_family_groups.items()):
        tid = fam
        idx = 2
        while tid in existing_term_ids:
            tid = f"{fam}_{idx}"
            idx += 1
        tname = _humanize_name(fam)
        if tname in existing_term_names:
            tname = f"{tname} ({tid})"
        synonyms = sorted({fam, _humanize_name(fam), *tbls})
        fam_descs = [prior_tables[t]["description"] for t in tbls if prior_tables.get(t, {}).get("description")]
        term_desc = (
            " ".join(dict.fromkeys(fam_descs))
            if fam_descs
            else f"Auto-scaffolded term family for tables: {', '.join(tbls)}."
        )
        terms.append(
            TermSpec(
                id=tid,
                name=tname,
                status="draft",
                description=term_desc,
                synonyms=synonyms,
                tables=tbls,
                term_family=fam,
            )
        )
        existing_term_ids.add(tid)
        existing_term_names.add(tname)
        added_terms += 1

    for tbl in new_singletons:
        t_info = catalog[tbl]
        tid = tbl
        idx = 2
        while tid in existing_term_ids:
            tid = f"{tbl}_{idx}"
            idx += 1
        orig = str(t_info.get("original_name") or tbl)
        tname = orig if orig not in existing_term_names else _humanize_name(tbl)
        if tname in existing_term_names:
            tname = f"{tname} ({tid})"
        synonyms = sorted({tbl, orig, _humanize_name(tbl)})
        pt = prior_tables.get(tbl, {})
        base_desc = pt.get("description") or f"Auto-scaffolded term for table {tbl} ({t_info['row_count']} rows)."
        if pt.get("grain_hint") and "grain:" not in base_desc.lower():
            base_desc = f"{base_desc} (Grain: {pt['grain_hint']})"
        terms.append(
            TermSpec(
                id=tid,
                name=tname,
                status="draft",
                description=base_desc,
                synonyms=synonyms,
                tables=[tbl],
            )
        )
        existing_term_ids.add(tid)
        existing_term_names.add(tname)
        added_terms += 1

    # Map each physical table to its owning term_id
    table_to_term_id: dict[str, str] = {}
    for term in terms:
        for tbl in term.tables:
            table_to_term_id.setdefault(tbl, term.id)

    fk_sources = {(r["source_table"], r["source_column"]) for r in fk_rows}
    added_attrs = 0
    for tbl, t_info in sorted(catalog.items()):
        term_id = table_to_term_id.get(tbl)
        if not term_id:
            continue
        for cname, c_info in t_info["columns"].items():
            if (tbl, cname) in existing_attr_keys:
                continue
            aid = f"{tbl}.{cname}"
            idx = 2
            while aid in existing_attr_ids:
                aid = f"{tbl}.{cname}_{idx}"
                idx += 1
            role = _infer_attribute_role(cname, c_info, fk_sources, tbl)
            pc = prior_cols.get((tbl, cname), {})
            rhint = str(pc.get("role_hint") or "").strip().lower()
            if rhint in VALID_ROLES and (role not in ("foreign_key", "primary_key") or rhint == "primary_key"):
                role = rhint
            attr_desc_parts: list[str] = []
            if pc.get("description"):
                attr_desc_parts.append(str(pc["description"]).strip())
            else:
                attr_desc_parts.append(f"Column {tbl}.{cname} ({c_info['logical_type']}).")
            if pc.get("enum_hint"):
                attr_desc_parts.append(f"Values: {pc['enum_hint']}")
            orig_col = str(c_info.get("original_name") or cname)
            attributes.append(
                AttributeSpec(
                    id=aid,
                    term_id=term_id,
                    name=orig_col,
                    table=tbl,
                    column=cname,
                    role=role,
                    status="draft",
                    description=" ".join(attr_desc_parts),
                )
            )
            existing_attr_keys.add((tbl, cname))
            existing_attr_ids.add(aid)
            added_attrs += 1

    # Pick default edge per directed table pair ranked by (sql_join_freq, has_ddl_or_dict, join_match_ratio, confidence)
    pair_best: dict[tuple[str, str], tuple[tuple[int, int, float, float], int]] = {}
    for idx, r in enumerate(fk_rows):
        pair = (r["source_table"], r["target_table"])
        key = (r["source_table"], r["source_column"], r["target_table"], r["target_column"])
        d_row = decision_map.get(key)
        p_row = prior_rel_summary.get(key)
        if d_row is not None:
            pkinds = set(json.loads(d_row.get("prior_kinds_json") or "[]"))
            sql_freq = int(d_row.get("prior_frequency") or 0)
            has_ddl_or_dict = 1 if ("ddl_fk" in pkinds or "dictionary_fk" in pkinds) else 0
            conf = float(d_row.get("confidence") or 0.0)
        elif p_row is not None:
            sql_freq = int(p_row["sql_join_freq"])
            has_ddl_or_dict = 1 if p_row["has_ddl_or_dict"] else 0
            conf = float(r["containment"] or 0.0)
        else:
            sql_freq = 0
            has_ddl_or_dict = 0
            conf = float(r["containment"] or 0.0)

        rank = (sql_freq, has_ddl_or_dict, float(r["join_match_ratio"] or 0.0), conf)
        if pair not in pair_best or rank > pair_best[pair][0]:
            pair_best[pair] = (rank, idx)

    existing_default_pairs = {
        (r.source_table, r.target_table) for r in relationships if r.is_default
    }
    added_rels = 0
    for idx, r in enumerate(fk_rows):
        key = (r["source_table"], r["source_column"], r["target_table"], r["target_column"])
        if key in existing_rel_keys:
            continue
        rid = f"rel_{r['source_table']}_{r['source_column']}_to_{r['target_table']}_{r['target_column']}"
        c_idx = 2
        while rid in existing_rel_ids:
            rid = f"{rid}_{c_idx}"
            c_idx += 1
        pair = (r["source_table"], r["target_table"])
        is_def = (pair not in existing_default_pairs) and (pair_best[pair][1] == idx)
        if is_def:
            existing_default_pairs.add(pair)
        d_row = decision_map.get(key)
        conf_val = float(d_row["confidence"]) if d_row is not None else round(0.55 * float(r["containment"] or 0.0) + 0.15 * float(r["join_match_ratio"] or 0.0), 4)
        ev_sum = str(d_row["evidence_summary"]) if d_row is not None else f"C={r['containment']:.0%}, M={r['join_match_ratio']:.0%}"
        relationships.append(
            RelationshipSpec(
                id=rid,
                source_table=r["source_table"],
                source_column=r["source_column"],
                target_table=r["target_table"],
                target_column=r["target_column"],
                cardinality=r["cardinality"],
                is_default=is_def,
                status="draft",
                description=(
                    f"Data-confirmed join ({r['containment']:.0%} containment, "
                    f"{r['join_match_ratio']:.0%} row match)."
                ),
                confidence=conf_val,
                evidence_summary=ev_sum,
            )
        )
        existing_rel_keys.add(key)
        existing_rel_ids.add(rid)
        added_rels += 1

    doc = OntologyDocument(
        version=existing_doc.version if existing_doc else 1,
        workspace=workspace,
        terms=terms,
        attributes=attributes,
        relationships=relationships,
        metrics=metrics,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        miniyaml.safe_dump(ontology_to_dict(doc), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    return {
        "ok": True,
        "workspace": workspace,
        "yaml_path": str(out_path),
        "terms_total": len(terms),
        "attributes_total": len(attributes),
        "relationships_total": len(relationships),
        "metrics_total": len(metrics),
        "added_terms": added_terms,
        "added_attributes": added_attrs,
        "added_relationships": added_rels,
        "needs_repair_count": len(needs_repair_rows),
        "diagnostics_summary": (
            f"{len(needs_repair_rows)} FK(s) flagged as needs_repair (run explain or inspect _catalog_fk_decisions)."
            if needs_repair_rows
            else "No broken FKs in diagnostics queue."
        ),
    }


def compile_ontology(
    workspace: str, yaml_path: str | Path, base_dir: str | Path | None = None
) -> dict[str, Any]:
    """Validate *yaml_path* against the physical catalog and SQLite, then atomically compile into `_ont_*`."""
    in_path = _assert_safe_path(yaml_path)
    doc = parse_ontology_yaml(in_path)
    workspace_db_path(workspace, base_dir=base_dir, must_exist=True)

    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as ro_conn:
        catalog = load_catalog(ro_conn)

        # Verify physical tables and columns
        for term in doc.terms:
            for tbl in term.tables:
                if tbl not in catalog:
                    raise OntologyValidationError(
                        f"Term {term.id!r} references missing catalog table {tbl!r}."
                    )

        for attr in doc.attributes:
            if attr.table not in catalog:
                raise OntologyValidationError(
                    f"Attribute {attr.id!r} references missing table {attr.table!r}."
                )
            if attr.column not in catalog[attr.table]["columns"]:
                raise OntologyValidationError(
                    f"Attribute {attr.id!r} references missing column {attr.table}.{attr.column}."
                )

        compiled_rels: list[tuple[Any, ...]] = []
        for rel in doc.relationships:
            if rel.source_table not in catalog or rel.source_column not in catalog[rel.source_table]["columns"]:
                raise OntologyValidationError(
                    f"Relationship {rel.id!r} references missing source column {rel.source_table}.{rel.source_column}."
                )
            if rel.target_table not in catalog or rel.target_column not in catalog[rel.target_table]["columns"]:
                raise OntologyValidationError(
                    f"Relationship {rel.id!r} references missing target column {rel.target_table}.{rel.target_column}."
                )
            qs = quote_ident(rel.source_table)
            qsc = quote_ident(rel.source_column)
            qt = quote_ident(rel.target_table)
            qtc = quote_ident(rel.target_column)
            join_sql = f"SELECT 1 FROM {qs} AS s JOIN {qt} AS t ON s.{qsc} = t.{qtc} LIMIT 1"
            insp = inspect_sql(ro_conn, join_sql)
            if not insp.ok:
                raise OntologyValidationError(
                    f"Relationship {rel.id!r} failed SQL verification: {insp.error}"
                )
            ro_conn.execute(join_sql).fetchall()
            src_nn = int(
                ro_conn.execute(f"SELECT COUNT({qsc}) FROM {qs}").fetchone()[0] or 0
            )
            join_cnt = int(
                ro_conn.execute(
                    f"SELECT COUNT(*) FROM {qs} AS s JOIN {qt} AS t ON s.{qsc} = t.{qtc}"
                ).fetchone()[0]
                or 0
            )
            ratio = round(join_cnt / src_nn, 6) if src_nn > 0 else 0.0
            compiled_rels.append(
                (
                    rel.id,
                    rel.source_table,
                    rel.source_column,
                    rel.target_table,
                    rel.target_column,
                    rel.cardinality,
                    1 if rel.is_default else 0,
                    rel.status,
                    ratio,
                    rel.description,
                    rel.confidence,
                    rel.evidence_summary or "",
                    rel.repair_sql_hint or "",
                )
            )

        compiled_metrics: list[tuple[Any, ...]] = []
        for met in doc.metrics:
            insp = inspect_sql(ro_conn, met.sql)
            if not insp.ok:
                raise OntologyValidationError(
                    f"Metric {met.id!r} SQL failed safety/compile check: {insp.error}"
                )
            norm_sql = normalize_sql(insp.cleaned_sql)
            sql_sha = hashlib.sha256(norm_sql.encode("utf-8")).hexdigest()
            tables_list = sorted(insp.tables)
            where_list = extract_where_predicates(insp.cleaned_sql)
            compiled_metrics.append(
                (
                    met.id,
                    met.name,
                    met.term_id,
                    met.status,
                    met.description,
                    insp.cleaned_sql,
                    norm_sql,
                    sql_sha,
                    json.dumps(tables_list),
                    json.dumps(where_list, ensure_ascii=False),
                )
            )

    with closing(connect_rw(workspace, base_dir=base_dir)) as conn:
        # Atomic replacement inside single SQLite transaction
        with conn:
            conn.execute("DELETE FROM _ont_metrics")
            conn.execute("DELETE FROM _ont_relationships")
            conn.execute("DELETE FROM _ont_attributes")
            conn.execute("DELETE FROM _ont_terms")

            conn.executemany(
                """INSERT INTO _ont_terms (id, name, status, description, synonyms_json, tables_json, term_family)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        t.id,
                        t.name,
                        t.status,
                        t.description,
                        json.dumps(t.synonyms, ensure_ascii=False),
                        json.dumps(t.tables),
                        t.term_family,
                    )
                    for t in doc.terms
                ],
            )
            conn.executemany(
                """INSERT INTO _ont_attributes (id, term_id, name, table_name, column_name, role, status, description)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (a.id, a.term_id, a.name, a.table, a.column, a.role, a.status, a.description)
                    for a in doc.attributes
                ],
            )
            conn.executemany(
                """INSERT INTO _ont_relationships
                   (id, source_table, source_column, target_table, target_column, cardinality, is_default, status, verified_join_ratio, description, confidence, evidence_summary, repair_sql_hint)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                compiled_rels,
            )
            conn.executemany(
                """INSERT INTO _ont_metrics
                   (id, name, term_id, status, description, sql_text, normalized_sql, sql_sha256, tables_json, where_clauses_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                compiled_metrics,
            )
            conn.execute(
                """INSERT INTO _ont_meta (key, value) VALUES ('compiled_at', ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (now,),
            )

    return {
        "ok": True,
        "workspace": workspace,
        "yaml_path": str(in_path),
        "compiled_at": now,
        "terms": len(doc.terms),
        "attributes": len(doc.attributes),
        "relationships": len(compiled_rels),
        "metrics": len(compiled_metrics),
    }


def export_ossie(
    workspace: str, out_dir: str | Path, base_dir: str | Path | None = None
) -> dict[str, Any]:
    """Export compiled ontology to OSSIE 3-file format: semantic_model.yaml, ontology.yaml, mapping.yaml."""
    out_path = _assert_safe_path(out_dir)
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn:
        catalog = load_catalog(conn)
        terms = [dict(r) for r in conn.execute("SELECT * FROM _ont_terms ORDER BY id")]
        if not terms:
            raise ValueError(f"Workspace {workspace!r} has no compiled ontology; run compile first.")
        attrs = [dict(r) for r in conn.execute("SELECT * FROM _ont_attributes ORDER BY id")]
        rels = [dict(r) for r in conn.execute("SELECT * FROM _ont_relationships ORDER BY id")]
        metrics = [dict(r) for r in conn.execute("SELECT * FROM _ont_metrics ORDER BY id")]

    warnings: list[str] = []
    attrs_by_table: dict[str, list[dict[str, Any]]] = {}
    attrs_by_term: dict[str, list[dict[str, Any]]] = {}
    for a in attrs:
        attrs_by_table.setdefault(a["table_name"], []).append(a)
        attrs_by_term.setdefault(a["term_id"], []).append(a)

    # 1. semantic_model.yaml
    datasets: list[dict[str, Any]] = []
    for tbl, t_info in sorted(catalog.items()):
        t_attrs = {a["column_name"]: a for a in attrs_by_table.get(tbl, [])}
        fields: list[dict[str, Any]] = []
        for cname, c_info in t_info["columns"].items():
            a = t_attrs.get(cname)
            fields.append(
                {
                    "name": cname,
                    "data_type": c_info["sqlite_type"],
                    "role": a["role"] if a else "dimension",
                    "description": a["description"] if a else "",
                }
            )
        datasets.append(
            {
                "name": tbl,
                "original_name": t_info["original_name"],
                "row_count": t_info["row_count"],
                "fields": fields,
            }
        )

    metric_names_seen: dict[str, int] = {}
    exported_metrics: list[dict[str, Any]] = []
    for m in metrics:
        norm_name = m["name"].strip().lower()
        metric_names_seen[norm_name] = metric_names_seen.get(norm_name, 0) + 1
        if metric_names_seen[norm_name] > 1:
            warnings.append(f"Duplicate metric name detected during OSSIE export: {m['name']!r}")
        exported_metrics.append(
            {
                "id": m["id"],
                "name": m["name"],
                "status": m["status"],
                "description": m["description"],
                "sql": m["sql_text"],
                "tables": json.loads(m["tables_json"] or "[]"),
            }
        )

    semantic_model = {
        "version": 1,
        "workspace": workspace,
        "datasets": datasets,
        "relationships": [
            {
                "id": r["id"],
                "from_dataset": r["source_table"],
                "from_field": r["source_column"],
                "to_dataset": r["target_table"],
                "to_field": r["target_column"],
                "cardinality": r["cardinality"],
                "is_default": bool(r["is_default"]),
                "status": r["status"],
            }
            for r in rels
        ],
        "metrics": exported_metrics,
    }

    # 2. ontology.yaml & 3. mapping.yaml
    entity_types: list[dict[str, Any]] = []
    mappings: list[dict[str, Any]] = []
    for t in terms:
        t_tables = json.loads(t["tables_json"] or "[]")
        t_synonyms = json.loads(t["synonyms_json"] or "[]")
        t_attrs = attrs_by_term.get(t["id"], [])
        if len(t_tables) > 1:
            warnings.append(
                f"Multi-table term {t['id']!r} spans {len(t_tables)} tables ({', '.join(t_tables)}); projected per table in mapping.yaml."
            )
        entity_types.append(
            {
                "id": t["id"],
                "name": t["name"],
                "status": t["status"],
                "description": t["description"],
                "synonyms": t_synonyms,
                "properties": [
                    {
                        "id": a["id"],
                        "name": a["name"],
                        "role": a["role"],
                        "status": a["status"],
                    }
                    for a in t_attrs
                ],
            }
        )
        for tbl in t_tables:
            tbl_attrs = [a for a in t_attrs if a["table_name"] == tbl]
            mappings.append(
                {
                    "concept_id": t["id"],
                    "dataset": tbl,
                    "field_mappings": [
                        {
                            "property_id": a["id"],
                            "property_name": a["name"],
                            "field": a["column_name"],
                        }
                        for a in tbl_attrs
                    ],
                }
            )

    ontology_doc = {"version": 1, "workspace": workspace, "entity_types": entity_types}
    mapping_doc = {"version": 1, "workspace": workspace, "mappings": mappings}

    out_path.mkdir(parents=True, exist_ok=True)
    sm_path = out_path / "semantic_model.yaml"
    ont_path = out_path / "ontology.yaml"
    map_path = out_path / "mapping.yaml"

    sm_path.write_text(miniyaml.safe_dump(semantic_model, sort_keys=False, allow_unicode=True), encoding="utf-8")
    ont_path.write_text(miniyaml.safe_dump(ontology_doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    map_path.write_text(miniyaml.safe_dump(mapping_doc, sort_keys=False, allow_unicode=True), encoding="utf-8")

    return {
        "ok": True,
        "workspace": workspace,
        "out_dir": str(out_path),
        "files": [str(sm_path), str(ont_path), str(map_path)],
        "warnings": warnings,
    }
