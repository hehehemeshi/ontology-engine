# Approved Implementation Plan: `ontology-engine` v0.1

Status: Approved by user (`2026-11-29`).
Planner / Reviewer: Gemini 4 Carbon (`pro`) — **no direct coding**.
Implementer: Gemini 4 Hydrogen (`flash`) — **1 sequential worker**.

## Checkpoint Status
- **Completed before handoff:**
  - `pyproject.toml`, `.gitignore`, `AGENTS.md`
  - `src/ontology_engine/__init__.py`
  - `src/ontology_engine/budget.py`
  - `src/ontology_engine/store.py`
  - `src/ontology_engine/ingest.py`
- **Remaining for Hydrogen (`flash`) to implement & verify:**
  - Component 3: `profiler.py`, `schema.py`, `compiler.py`
  - Component 4: `search.py`, `guardrails.py`
  - Component 5: `mcp_server.py`, `cli.py`, `__main__.py`, `README.md`, `skills/ontology-builder/SKILL.md`, `skills/ontology-analyst/SKILL.md`
  - Verification: `tests/test_ingest_and_store.py`, `tests/test_profiler_and_fk.py`, `tests/test_compiler_and_ossie.py`, `tests/test_search_and_joins.py`, `tests/test_guardrails_and_mcp.py`, plus read-only smoke test on `D:\_PARA\Claude\temp\C1551-Incident and Investigation.xlsx`.

---

## Specification Details

### Component 3: Deterministic Profiler, FK Verifier & `ontology.yaml` Compiler
1. **`src/ontology_engine/profiler.py`:**
   - `profile_workspace(workspace, base_dir=None) -> dict`:
     - Updates `_catalog_tables` and `_catalog_columns` for all ingested tables.
     - Computes per-column `non_null_count`, `null_count`, `distinct_count`, `distinct_ratio` (`distinct_count / non_null_count` when `non_null_count > 0`, else `None`), `is_unique` (`distinct_ratio == 1.0 and null_count == 0 and non_null_count > 0`), `is_key_candidate` (`distinct_ratio is not None and distinct_ratio >= 0.95 and non_null_count > 0`), `min_value`, `max_value`, `sample_values` (up to 8 distinct non-null values ordered deterministically), and inferred `date_format` (`YYYY-MM-DD`, `YYYY-MM-DDTHH:MM:SS`, etc.).
     - **Term Family Detection:** Groups tables with identical or >=80% overlapping column names that differ by version/archive prefix or suffix (`old_orders` / `new_orders`, `orders_2025` / `orders_2026`) and records `term_family` on `_catalog_tables` (e.g., family base name `"orders"`, while keeping distinct prefix/suffix tables separated so cross-family FKs are never inferred across different prefixes like `old_*` -> `new_*`! Wait: clarify exact rule: if `old_customers` and `old_orders` share prefix `old_`, and `new_customers` and `new_orders` share prefix `new_`, or if two copies of `customers` exist (`old_customers`, `new_customers`), prevent `old_orders.customer_id` from linking to `new_customers.customer_id`! Specifically: extract version/env tag like `old`, `new`, `v1`, `v2`, `2024`, `2025`, `archive`, `staging` as `family_tag`; tables with different non-empty `family_tag`s must NEVER be linked by inferred FKs, and tables sharing the same base stem `customers` get grouped under `term_family = "customers"`!).
     - **Data-Confirmed Foreign Key Discovery (`_catalog_fk_candidates`):**
       - Candidate target columns: `is_key_candidate == True` (or `is_unique == True`).
       - Candidate source columns: compatible type (both numeric or both text), not the exact same `(table, column)`.
       - **Dense short integer guard:** If target or source column is integer with `min >= 0` and `max <= 16` and `distinct_count <= 16`, reject UNLESS `source_column` explicitly matches `target_column` or `<target_table_singular>_id` / `<target_table>_id`.
       - **Cross-copy guard:** Reject if both tables have non-empty version/copy tags (`old_`, `new_`, `archive_`, year prefix/suffix) that differ from each other!
       - **Containment + Live JOIN check:** Compute distinct non-null containment `|FK_distinct ∩ PK_distinct| / |FK_distinct| >= 0.80` AND run `SELECT COUNT(*) FROM src JOIN tgt ON src.col = tgt.col` (`join_match_count > 0`, `join_match_ratio = join_match_count / src_non_null_count`). Determine cardinality (`one_to_one` if source column `is_unique`, else `many_to_one`). Store in `_catalog_fk_candidates`.
2. **`src/ontology_engine/schema.py`:**
   - Dataclasses / validation functions for `OntologyDocument`, `TermSpec`, `AttributeSpec`, `RelationshipSpec`, `MetricSpec`.
   - Valid `status`: `"draft"` or `"certified"`.
   - Valid `role`: `"primary_key"`, `"foreign_key"`, `"dimension"`, `"measure"`, `"timestamp"`.
   - Valid `cardinality`: `"many_to_one"`, `"one_to_one"`, `"bridge"`.
3. **`src/ontology_engine/compiler.py`:**
   - `scaffold_ontology(workspace, yaml_path, base_dir=None) -> dict`:
     - Builds a draft `ontology.yaml` from `_catalog_tables`, `_catalog_columns`, and `_catalog_fk_candidates` (all generated items have `status: "draft"`).
     - **Non-destructive merge:** If `yaml_path` already exists, loads existing YAML and preserves all existing `terms`, `attributes`, `relationships`, and `metrics` (especially `status: "certified"`, custom `description`s, `synonyms`, `is_default`, and `metrics`), only adding newly discovered tables, attributes, or candidate relationships as `status: "draft"`.
   - `compile_ontology(workspace, yaml_path, base_dir=None) -> dict`:
     - Parses & validates `yaml_path` via `schema.py`.
     - Verifies every referenced `table` and `column` exists in `_catalog_tables` / `_catalog_columns`.
     - Verifies every `relationship` compiles and executes `SELECT 1 FROM src JOIN tgt ON src.col = tgt.col LIMIT 1` (recording actual `verified_join_ratio`).
     - Verifies every `metric.sql` passes `inspect_sql(conn, metric.sql)` (`ok == True`, single `SELECT`/`WITH`, no disallowed actions), normalizes SQL, computes SHA-256 fingerprint, extracts referenced `tables` and normalized `WHERE` conjuncts.
     - Atomically replaces `_ont_terms`, `_ont_attributes`, `_ont_relationships`, `_ont_metrics`, and updates `_ont_meta('compiled_at', ...)`; rolls back completely on any validation error!
   - `export_ossie(workspace, out_dir, base_dir=None) -> dict`:
     - Writes `semantic_model.yaml` (datasets, fields, relationships, metrics), `ontology.yaml` (entity types/concepts, synonyms, properties), and `mapping.yaml` (links concepts to datasets) in `out_dir`, returning warnings if any multi-table Term had to be projected per table or if duplicate metric names exist.

### Component 4: Hybrid Search, Join Graph & Guardrailed SQL Execution
1. **`src/ontology_engine/search.py`:**
   - `build_vectors(workspace, base_dir=None, embedder=None) -> dict`:
     - Optional offline Granite embedder loader (`ONTOLOGY_ENGINE_MODEL_CACHE` or `.local/model-cache` or read-only `D:\_PARA\Claude\projects\personal-cognitive-system-agent-pack-v0.1\.local\model-cache` if present, strictly with `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` and `TEMP` confined to `.local/tmp`). Never accesses the network; if unavailable, returns cleanly with `lexical_only: True`.
   - `search_ontology(workspace, query, kinds=None, certified_only=False, limit=10, base_dir=None) -> dict`:
     - Searches `_ont_terms` (`kind="term"`), `_ont_attributes` (`kind="attribute"`), and `_ont_metrics` (`kind="metric"`).
     - Combines vector cosine similarity (`0.7 * cosine + 0.3 * lexical`) when fresh vectors exist, or lexical token + substring coverage otherwise.
     - Governance & identifier boosts: `+0.10` when `status == "certified"`, `+0.25` on exact normalized name/column/id match.
     - Returns mapped tables/columns, `distinct_ratio`, sample values, `status`, and 1-hop related terms, fitted via `budget.fit(..., "results")`.
   - `get_term(workspace, term_name_or_id, base_dir=None) -> dict`:
     - Full Term details, attributes (with catalog column stats & sample values), incoming/outgoing relationships, and attached metrics.
   - `get_metric(workspace, metric_name_or_id, base_dir=None) -> dict`:
     - Full Metric details (`sql`, `status`, `term_id`, `tables`, `sql_sha256`, lineage).
   - `find_join_path(workspace, source, target, base_dir=None) -> dict`:
     - Resolves `source` and `target` (each may be a Term id/name or physical `table_name`).
     - Builds a `networkx` graph over `_ont_relationships` (preferring `is_default=1` and `status='certified'` via lower edge weight, e.g., weight `1.0` for default+certified, `1.2` for default+draft, `2.0` for non-default).
     - Finds shortest path, emits step-by-step SQL `JOIN` conditions, edge directions (`many_to_one` vs. `one_to_many` traversal), `draft` relationship warnings, and `fanout_risk: bool` (True if traversing any edge in `one_to_many` direction or joining a non-unique column).
   - `check_answerable(workspace, concepts: list[str], base_dir=None) -> dict`:
     - Scores each concept in `concepts` against Terms, Attributes, and Metrics; a concept is covered if its top semantic/lexical match passes threshold (`>= 0.35`). Returns `coverage_ratio` (`0.0..1.0`), `covered` (with `status: certified | draft`), and `uncovered`.
2. **`src/ontology_engine/guardrails.py`:**
   - `normalize_sql(sql: str) -> str` and `extract_where_predicates(sql: str) -> list[str]`.
   - `validate_sql(workspace, sql, retrieved_tables=None, retrieved_metrics=None, base_dir=None) -> dict`:
     - Runs `inspect_sql(conn, sql)`.
     - On compilation error (`no such table: X` or `no such column: Y`), extracts `X`/`Y` and appends `difflib.get_close_matches` suggestions from `_catalog_tables` / `_catalog_columns`.
     - **Retrieval-Scope Gate (Hard Block when `retrieved_tables is not None`):** If `inspection.tables - retrieved_tables` is non-empty, returns `ok=False`, `blocked_reason="unretrieved_tables"`, naming the un-retrieved tables and instructing the caller to run `search_ontology`, `get_term`, or `find_join_path` first.
     - **Join-Fanout Check:** Detects when `inspection.functions & {"SUM", "AVG", "COUNT"}` is non-empty (excluding pure `COUNT(DISTINCT ...)` when no `SUM`/`AVG` or `COUNT(*)`/`COUNT(col)` is present), `len(inspection.tables) >= 2`, outer query joins multiple physical tables without pre-aggregating in a materialized subquery/CTE, and a joined table's join key in `_ont_relationships` / `_catalog_columns` is non-unique (`is_unique == False` / `distinct_ratio < 1.0`) while an aggregate reads columns of another table! Records `fanout_warnings`.
     - **Certification & 3-Tier Provenance:**
       - Checks `_ont_terms`, `_ont_relationships`, and `_ont_metrics` touched by the query; lists any `status == 'draft'` items in `certification.draft_elements_used`.
       - Evaluates `_ont_metrics`:
         - `executed`: `normalize_sql(sql)` equals `metric.normalized_sql` or embeds `metric.normalized_sql` verbatim inside `normalize_sql(sql)`.
         - `referenced`: `set(metric.tables) <= inspection.tables` and `metric.where_clauses` is non-empty and every clause in `metric.where_clauses` appears in `extract_where_predicates(sql)`.
         - `retrieved`: `metric.id` in `(retrieved_metrics or set())` and neither `executed` nor `referenced`.
   - `run_sql(workspace, sql, allow_warnings=False, limit=100, retrieved_tables=None, retrieved_metrics=None, base_dir=None) -> dict`:
     - Caps `limit` at `200` (`max(1, min(int(limit), 200))`).
     - Calls `validate_sql(...)`; if hard-blocked (`not ok`), returns structured error immediately.
     - If `fanout_warnings` is non-empty and `not allow_warnings`, returns `ok=False`, `blocked_reason="fanout_warning"`, `warnings=fanout_warnings`, instructing caller to aggregate in a CTE or pass `allow_warnings=True`.
     - Executes read-only SQL (fetching up to `limit + 1` rows to detect row truncation, truncating cell strings >200 chars).
     - **0-Row Literal Filter Probe:** If result has `0` rows, SQL contains a `WHERE` clause, and `not allow_warnings`: parses `col = 'val'` / `col IN (...)` / `col LIKE '...'` predicates against `inspection.tables`, probes SQLite for case-insensitive matches (`COLLATE NOCASE`), top 8 distinct stored values, and `MIN`/`MAX`, returning `ok=False`, `blocked_reason="empty_result_probe"`, `filter_probes=[...]` (pass `allow_warnings=True` to accept 0 rows when genuine).
     - Otherwise returns `ok=True`, `sql`, `columns`, `rows`, `certification`, `metrics_provenance`, fitted via `budget.fit(..., "rows")`.

### Component 5: Curated 8-Tool `FastMCP` Server, CLI & Agent Skills
1. **`src/ontology_engine/mcp_server.py`:**
   - `make_server(base_dir=None) -> FastMCP` exposing the 8 read-only tools (`list_workspaces`, `check_answerable`, `search_ontology`, `get_term`, `find_join_path`, `get_metric`, `validate_sql`, `run_sql`) with `ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)`.
   - Tracks session state `retrieved_tables_by_workspace: dict[str, set[str]]` and `retrieved_metrics_by_workspace: dict[str, set[str]]` so `search_ontology`, `get_term`, and `find_join_path` automatically register surfaced physical tables, and `search_ontology` / `get_term` / `get_metric` register surfaced metrics!
2. **`src/ontology_engine/cli.py` & `src/ontology_engine/__main__.py`:**
   - Full CLI (`python -m ontology_engine ...`): `ingest`, `profile`, `scaffold`, `compile`, `embed`, `workspaces`, `search`, `term`, `join-path`, `metric`, `check-answerable`, `validate-sql`, `sql` (with `--allow-warnings` and `--limit`), `export-ossie`, `serve-mcp`.
3. **Agent Skills & `README.md`:**
   - `skills/ontology-builder/SKILL.md`
   - `skills/ontology-analyst/SKILL.md`
   - `README.md` with quickstart, architecture, CLI usage, and MCP config snippet.

### Verification Commands
Use `C:/Users/PC/miniconda3/python.exe` with `PYTHONPATH` set to `D:\_PARA\Claude\projects\ontology-engine\src` (no `pip install`!).
1. Unit test suite:
   `C:/Users/PC/miniconda3/python.exe -B -m unittest discover -s D:/_PARA/Claude/projects/ontology-engine/tests -p "test_*.py" -v`
2. Read-only smoke test on `D:\_PARA\Claude\temp\C1551-Incident and Investigation.xlsx`:
   Verify SHA-256 of the `.xlsx` file before and after running `ingest`, `profile`, `scaffold`, `compile`, `search`, `check-answerable`, and `sql` into `.local/workspaces/c1551_smoke/`.
