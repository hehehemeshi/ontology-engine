# Ontology Engine (`ontology-engine` v0.3.0) — Detailed Implementation Specification

**Version:** `0.3.0`  
**License:** Apache-2.0  
**Python Requirement:** `>= 3.11` (`dependencies = ["pyarrow>=26.0.1", "sentence-transformers>=6.3.0"]`, with 100% pure-stdlib fallbacks enabling zero-install single-file `bin/ontology-engine.pyz` execution under `python -I`)  
**Design Posture:** Zero-LLM, 100% offline, deterministic prior-informed & explainable (`xAI`) ontology compiler and C-level read-only SQL JSON-RPC 2.0 `stdio` MCP analytics server. *(See also the interactive standalone HTML version: [docs/IMPLEMENTATION_SPEC.html](IMPLEMENTATION_SPEC.html).)*

---

## 1. System Overview & Architectural Principles

`ontology-engine` bridges raw enterprise tabular files (`.xlsx`, `.xlsm`, `.csv`, `.tsv`, `.parquet`, `.sqlite`/`.db`) and AI/BI SQL consumers without sending raw data or schemas to external LLMs during ingestion, profiling, or compilation.

### Core Invariants
1. **Untrusted Data Isolation:** Every ingested workbook, sheet name, header, cell value, and external YAML file is treated strictly as `UNTRUSTED_SOURCE_DATA`.
2. **Read-Only Source Guarantee:** Input files are never modified; Excel workbooks are opened with `read_only=True, data_only=True`, external SQLite files via `?mode=ro` URI, and SHA-256 digests govern idempotent skips.
3. **Confined Workspace Storage:** All SQLite databases, draft/compiled ontologies, temporary directories, and optional vector caches reside inside `<local_dir>/workspaces/<slug>/` (default `<repo>/.local/workspaces/<slug>/`), rejecting path traversal (`..`), symlinks, and NTFS junctions.
4. **Draft vs. Certified Governance:** Auto-scaffolded ontology items always start as `status: draft`. Only explicit human curation promotes items to `status: certified`, and every SQL validation/execution response discloses `draft` dependencies.
5. **Defense-in-Depth Read-Only SQL:** Queries pass five sequential gates before returning rows: single-statement lexical check, SQLite C-level `set_authorizer` (`SELECT`/`READ`/`FUNCTION`/`RECURSIVE` only, internal `_meta_*`/`_catalog_*`/`_ont_*`/`sqlite_*` tables denied), session retrieval-scope check, 3-pass join-fanout detector, and 0-row literal filter probing, capped by a hard `8,000`-character JSON output budget.

```
Read-Only Sources (.xlsx / .csv / .parquet / .sqlite) + Static Priors (.sql / Data Dictionaries)
        │
        ▼  [1] ingest.py + priors.py (SHA-256 idempotent, static non-executing SQL & dictionary parser)
Confined Workspace (.local/workspaces/<slug>/store.sqlite3) [14 internal _-prefixed tables]
  ├── Physical Data Tables ("orders", "customers", ...)
  ├── _meta_sources + _prior_tables, _prior_columns, _prior_relationships
  └── _catalog_tables, _catalog_columns, _catalog_fk_candidates, _catalog_fk_decisions
        │
        ▼  [2] profiler.py + diagnostics.py (4-stage multi-evidence FK scorer + T1..T5 repair probes)
        ▼  [3] compiler.py :: scaffold_ontology() -> prior-enriched draft ontology.yaml + is_default tie-break
        ▼  [Human Curation: inspect xAI ledger/HTML, review needs_repair SQL hints, certify metrics]
        ▼  [4] compiler.py :: compile_ontology() -> atomic transaction into _ont_* tables
  ├── _ont_meta, _ont_terms, _ont_attributes, _ont_relationships (+confidence/evidence/hint), _ont_metrics
  └── _ont_vectors (optional offline embeddings via search.py :: build_vectors)
        │
        ▼  [5] mcp_server.py (9 StdioMCPServer tools incl. explain_relationships) / cli.py (17 subcommands)
Guardrailed Analytics (guardrails.py + store.py authorizer + budget.py 8000-char fit)
```

---

## 2. Package Layout & Module Responsibilities

| Module | Responsibility |
| :--- | :--- |
| `src/ontology_engine/__init__.py` | Package version (`0.3.0`) export. |
| `src/ontology_engine/__main__.py` | `python -m ontology_engine` entrypoint delegating to `cli.main()`. |
| `src/ontology_engine/budget.py` | Hard `8,000`-character JSON response budgeter (`fit()`) with chunked list trimming and scalar fallback envelope. |
| `src/ontology_engine/store.py` | Workspace slug & `assert_safe_path` symlink/junction confinement, 14-table SQLite DDL (plus safe `ALTER TABLE` v0.2->v0.3 migrations), `?mode=ro` URI builder, C-level `set_authorizer`, single-`SELECT`/`WITH` lexical gate, and `EXPLAIN` SQL inspector. |
| `src/ontology_engine/xlsx_reader.py` | Pure-stdlib OpenXML (`.xlsx`/`.xlsm`) reader (`zipfile` + streaming `ET.iterparse`) with `<!DOCTYPE`/`<!ENTITY` XXE/Billion-Laughs blocking, 256 MiB / 200x zip-bomb guard, `sharedStrings` (`<rPh>`-safe), `1900`/`1904` serial date conversion, and stdlib `write_minimal_xlsx` fixture writer. |
| `src/ontology_engine/miniyaml.py` | Pure-stdlib safe YAML 1.2 subset parser/emitter rejecting tags (`!`/`!!`), anchors (`&`), aliases (`*`), and merge keys (`<<:`), preserving leading-zero strings and multiline `\|-` SQL blocks. |
| `src/ontology_engine/ingest.py` | Multi-format read-only ingestion (`.xlsx`/`.xlsm`, `.csv`/`.tsv`, `.json`/`.jsonl`, `.sqlite`, and optional lazy `pyarrow` `.parquet`), SHA-256 source deduplication, SQLite identifier sanitization, enterprise Excel header-row detector, and leading-zero-preserving column type inference. |
| `src/ontology_engine/priors.py` | Static non-executing prior parser (`ingest_priors`) for `.sql` DDL (`PRIMARY KEY`, `FOREIGN KEY`, `ALTER TABLE`, `COMMENT ON`, `sp_addextendedproperty`), View/Proc `JOIN ... ON` alias resolution & frequency mining (`sql_join`), and CSV/TSV/XLSX/JSON data dictionaries (`dictionary_fk`). |
| `src/ontology_engine/profiler.py` | Column statistics, version/archive term-family grouping, and 4-stage multi-evidence FK discovery (`use_priors`/`enable_diagnostics` toggles, Prior-Rescue candidate gate, strict typed `C_raw`/`M_raw`/`F_raw`, `selected`/`needs_repair`/`rejected` decision logging). |
| `src/ontology_engine/diagnostics.py` | Multi-evidence confidence formula (`compute_fk_confidence`), 5 non-destructive join repair probes (`T1..T5`), `explain_relationships` xAI query API, and standalone `design-system` HTML xAI report exporter (`export_xai_html`). |
| `src/ontology_engine/schema.py` | Dataclasses (`OntologyDocument`, `TermSpec`, `AttributeSpec`, `RelationshipSpec` with `confidence`/`evidence_summary`/`repair_sql_hint`, `MetricSpec`), enum/reference validators, and YAML (`miniyaml`), JSON, and TOML (`tomllib`) loading. |
| `src/ontology_engine/compiler.py` | Prior-enriched `scaffold_ontology()` with role-playing `is_default` tie-breaking (`(sql_join_freq, has_ddl_or_dict, join_match_ratio, confidence)`), atomic SQLite compilation, and 3-file OSSIE YAML export. |
| `src/ontology_engine/search.py` | Pure-stdlib Okapi BM25 (`k1=1.5, b=0.75`) + char 3-gram Jaccard + `array('f')`/`math` vector cosine search, `heapq` Dijkstra `find_join_path`, `get_term`, `get_metric`, and `check_answerable` (surfacing `confidence`, `evidence_summary`, `repair_sql_hint`). |
| `src/ontology_engine/guardrails.py` | Comment-stripping SQL normalizer, `WHERE`-conjunct extractor, typo suggester (`difflib`), retrieval-scope gate, 3-pass join-fanout detector, 3-tier metric provenance, and 0-row literal filter prober. |
| `src/ontology_engine/mcp_stdio.py` | Pure-stdlib JSON-RPC 2.0 MCP `stdio` transport (`initialize`, `ping`, `tools/list`, `tools/call`) with typed JSON Schema generation. |
| `src/ontology_engine/mcp_server.py` | Curated 9-tool `StdioMCPServer` with `READONLY_ANNOTATIONS` and per-workspace session state tracking (`retrieved_tables_by_workspace`, `retrieved_metrics_by_workspace`). |
| `src/ontology_engine/cli.py` | `argparse` CLI exposing all 17 lifecycle (`ingest-priors`, `explain`, etc.), query, export, and `serve-mcp` subcommands. |
| `scripts/benchmark_v03.py` | Live 6-scenario ablation benchmark (`B0` vs. `B1` v0.2 vs. `B2` v0.3) + external SQLite corpus adapter (`--external-sqlite-dir`) + benchmark/xAI HTML report generator. |
| `scripts/build_release.py` | Builds single-file `dist/ontology-engine.pyz` via `zipapp`, runs `python -I` isolated smoke tests (including `ingest-priors` & `explain`), and audits `dist/ontology-engine-v0.3.0.zip`. |

---

## 3. Physical Storage & SQLite Schema Specification (`store.py`)

### 3.1 Workspace Confinement Rules
- **Workspace Slug Pattern:** `^[a-z0-9][a-z0-9_-]{0,63}\Z` (`validate_workspace_slug`). Rejects uppercase characters, spaces, slashes, and `..`.
- **Storage Root Resolution (`resolve_local_dir`):**
  1. Explicit `--local-dir` / `base_dir` argument if supplied;
  2. Otherwise `ONTOLOGY_ENGINE_LOCAL_DIR` environment variable if set;
  3. Otherwise `<repo_root>/.local`.
- **Link Rejection:** Both `resolve_local_dir()`, `workspace_dir()`, `workspace_db_path()`, and `compiler._assert_safe_path()` verify `path.resolve() == path.absolute()` across ancestors so symlinks and Windows NTFS junctions cannot redirect reads/writes outside the workspace.

### 3.2 Internal System Tables DDL (`store.sqlite3`)
All internal tables start with `_`, allowing the C-level SQLite authorizer to block user/agent SQL queries from reading internal metadata (`tbl.startswith("_")`) or SQLite catalog tables (`tbl.lower().startswith("sqlite_")`):

1. **`_meta_sources`**: `(sha256 PRIMARY KEY, source_path, source_kind, tables_json, ingested_at)`
2. **`_catalog_tables`**: `(table_name PRIMARY KEY, original_name, source_sha256, row_count, term_family, profiled_at)`
3. **`_catalog_columns`**: `(table_name, column_name, original_name, ordinal_position, sqlite_type, logical_type, non_null_count, null_count, distinct_count, distinct_ratio, is_unique, is_key_candidate, min_value, max_value, date_format, sample_values_json, PRIMARY KEY (table_name, column_name))`
4. **`_catalog_fk_candidates`**: `(source_table, source_column, target_table, target_column, containment, join_match_count, join_match_ratio, cardinality, PRIMARY KEY (source_table, source_column, target_table, target_column))`
5. **`_ont_meta`**: `(key PRIMARY KEY, value)` — stores `compiled_at` UTC ISO-8601 timestamp.
6. **`_ont_terms`**: `(id PRIMARY KEY, name UNIQUE, status, description, synonyms_json, tables_json, term_family)`
7. **`_ont_attributes`**: `(id PRIMARY KEY, term_id, name, table_name, column_name, role, status, description)`
8. **`_ont_relationships`**: `(id PRIMARY KEY, source_table, source_column, target_table, target_column, cardinality, is_default, status, verified_join_ratio, description, confidence, evidence_summary, repair_sql_hint)`
9. **`_ont_metrics`**: `(id PRIMARY KEY, name UNIQUE, term_id, status, description, sql_text, normalized_sql, sql_sha256, tables_json, where_clauses_json)`
10. **`_ont_vectors`**: `(object_kind, object_id, model_hash, text_sha256, vector_json, PRIMARY KEY (object_kind, object_id))`
11. **`_prior_tables`**: `(table_name PRIMARY KEY, description, grain_hint, source_file)`
12. **`_prior_columns`**: `(table_name, column_name, role_hint, description, enum_hint, is_pk_hint, source_file, PRIMARY KEY (table_name, column_name))`
13. **`_prior_relationships`**: `(source_table, source_column, target_table, target_column, prior_kind, frequency, constraint_name, extra_join_pairs_json, source_file, PRIMARY KEY (source_table, source_column, target_table, target_column, prior_kind))`
14. **`_catalog_fk_decisions`**: `(source_table, source_column, target_table, target_column, decision, confidence, containment, join_match_count, join_match_ratio, cardinality, prior_kinds_json, prior_frequency, evidence_summary, rejection_or_issue_code, repair_strategy, repair_sql_hint, repaired_containment, repaired_join_ratio, sample_matches_json, sample_orphans_json, PRIMARY KEY (source_table, source_column, target_table, target_column))`

---

## 4. Stage-by-Stage Algorithmic Specification

### 4.1 Read-Only Ingestion (`ingest.py`)
- **SHA-256 Idempotency:** Computes streaming 1 MiB SHA-256 over each input file. If `sha256` exists in `_meta_sources` and `force=False`, ingestion skips with `reason: "identical_sha256"`. When a file at the same `source_path` changes content, its previous table names are reclaimed cleanly.
- **Identifier Sanitization (`sanitize_identifier`):** Lowercases headers/sheet names, replaces `[^a-z0-9_]+` with `_`, prefixes leading digits or reserved `_` / `sqlite_` prefixes with `col_` or `table_`, truncates base stems to 60 chars, and deduplicates collisions (`_2`, `_3`, ...).
- **Enterprise Excel Header Detection (`_select_excel_header_row`):** Scans the first 10 non-empty rows of each sheet and selects the earliest row achieving `>= 75%` (minimum 2) of the maximum non-empty cell count where at least half of non-empty cells are strings—automatically skipping single-cell report title banners in row 1.
- **Lossless Type & Leading-Zero Inference (`_infer_column_storage`):**
  - Native `int` -> `INTEGER`; native `int`/`float` mix -> `REAL` (`bool` normalized to `0`/`1`).
  - String columns (CSV/TSV): coerced to `INTEGER` or `REAL` **only** if every non-null trimmed value matches `NUMERIC_STR_RE` **and** zero values match `LEADING_ZERO_CODE_RE` (`^0\d+$`). Identifiers such as `'007'` or `'001'` remain `TEXT` verbatim.

### 4.2 Profiling, Term Families & FK Verification (`profiler.py`)
- **Column Metrics:**
  - `distinct_ratio = distinct_count / non_null_count` (`None` if `non_null_count == 0`).
  - `is_unique = (non_null_count > 0 and null_count == 0 and distinct_count == non_null_count)`.
  - `is_key_candidate = (distinct_ratio is not None and distinct_ratio >= 0.95 and non_null_count > 0)`.
  - `sample_values`: up to 8 deterministic `SELECT DISTINCT col ... ORDER BY col LIMIT 8` values (strings capped at 200 chars).
  - `date_format`: tested against 5 ordered regex patterns (`YYYY-MM-DD`, ISO-8601 `T`, `YYYY-MM-DD HH:MM:SS`, `YYYY/MM/DD`, `MM/DD/YYYY`) over up to 200 distinct values; assigned when `>= 90%` match.
- **Term-Family Grouping (`_detect_term_families`):** Strips leading/trailing lifecycle/version tokens (`old`, `new`, `archive`, `staging`, `prod`, `legacy`, `v1`, `2025`, `2026_q1`, etc.) and groups sibling tables sharing the same base stem **and** `>= 80%` Jaccard column-name overlap (`|C1 ∩ C2| / |C1 ∪ C2| >= 0.80`).
- **4-Stage Multi-Evidence FK Discovery & Diagnostics (`_discover_foreign_keys`, `diagnostics.py`):**
  - Supports `use_priors=True` and `enable_diagnostics=True` ablation toggles on `profile_workspace()`.
  - **Stage 1 (2-Stream Candidate Generation):** Stream 1 (`compatible type group` + `target key/PK`) UNION Stream 2 (`Prior-Rescue` from `_prior_relationships` — including reverse `sql_join` direction inference — and strong-entity-key name matches across differing SQLite types).
  - **Stage 2 (Structural Guards):** Blocks differing version/lifecycle copy tags (`cross_copy_guard`), tiny domains (`tiny_domain_guard`), and dense short integers `0..16` (`dense_short_int_guard`) unless backed by explicit FK naming or priors; logs blocked high-overlap traps as `decision='rejected'`.
  - **Stage 3 (Strict Typed Overlap):** Enforces type-group compatibility prior to `INTERSECT` / `JOIN` so SQLite does not silently coerce `TEXT` `'00105'` against `INTEGER` `105`; measures `C_raw`, `M_raw`, and `F_raw`.
  - **Stage 4 (Decision Ledger & 5-Probe Diagnostics):**
    - **Branch A (`selected`):** `same_tgroup` and `C_raw >= 0.80` and `F_raw <= 1.000001`. Computes bounded confidence `min(0.99, 0.55*C + 0.15*M + prior_boost + name_boost)`.
    - **Branch B (`needs_repair`):** Runs 5 non-destructive probes when a Prior or strong-entity-key pair fails clean selection (`T1 type_and_trim_case`, `T2 strip_leading_zeros`, `T3 strip_code_prefix`, `T4 composite_key_fanout_fix`, `T5 stale_extract_audit`), emitting `repair_sql_hint` and sample matches/orphans.
    - **Branch C (`rejected`):** Records structured rejection explanations in `_catalog_fk_decisions`.

### 4.3 Non-Destructive Scaffold, Atomic Compile & OSSIE Export (`schema.py`, `compiler.py`)
- **`ontology.yaml` Schema (`OntologyDocument`):**
  - `status`: `{"draft", "certified"}`
  - `AttributeSpec.role`: `{"primary_key", "foreign_key", "dimension", "measure", "timestamp"}`
  - `RelationshipSpec.cardinality`: `{"many_to_one", "one_to_one", "bridge"}`
- **Non-Destructive Merge (`scaffold_ontology`):** If `ontology.yaml` already exists, preserves all existing `terms`, `attributes`, `relationships`, and `metrics` (retaining human `certified` flags, descriptions, synonyms, `is_default` overrides, and custom SQL metrics) and appends only newly ingested tables/columns/FKs as `status: draft`.
- **Atomic Compilation (`compile_ontology`):**
  1. Validates YAML structure, unique IDs/names, and foreign `term_id` references.
  2. Verifies every mapped table and column exists in `_catalog_tables` / `_catalog_columns`.
  3. Compiles and executes `SELECT 1 FROM src JOIN tgt ON ... LIMIT 1` under `inspect_sql` for every relationship, computing live `verified_join_ratio`.
  4. Compiles every `metric.sql` via `inspect_sql`, normalizes SQL (`normalize_sql`), hashes with SHA-256, and extracts referenced physical tables + top-level `WHERE` conjuncts.
  5. Replaces `_ont_terms`, `_ont_attributes`, `_ont_relationships`, `_ont_metrics`, and `_ont_meta('compiled_at')` inside a **single SQLite transaction** (automatic full rollback if any check fails).
- **OSSIE 3-File Export (`export_ossie`):** Emits `semantic_model.yaml` (datasets, fields, relationships, metrics), `ontology.yaml` (entity types, synonyms, properties), and `mapping.yaml` (per-table concept-to-dataset field mappings, emitting explicit warnings when multi-table term families are projected across sibling tables).

### 4.4 Hybrid Search & Weighted Join Pathfinder (`search.py`)
- **Offline Vector Indexing & Model Guard (`build_vectors`, `_verify_safe_model_dir`):** Searches `ONTOLOGY_ENGINE_MODEL_CACHE`, `<local_dir>/model-cache`, or `ONTOLOGY_ENGINE_SHARED_MODEL_CACHE` with `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1`. Before calling `SentenceTransformer(str(model_dir), local_files_only=True, trust_remote_code=False)`, `_verify_safe_model_dir()` rejects any `.py`, `.pkl`, `.pickle`, `.bin`, `.pt`, or symlink inside `model_dir` (enforcing `.safetensors` weights), blocks `auto_map` and `_attn_implementation_internal` in `config.json` (`CVE-2026-4372`), and restricts `modules.json` `"type"` values to `sentence_transformers.models.*` (`CVE-2026-68770`). If no safe local model is available, returns `lexical_only: True` with zero network calls.
- **Hybrid Ranking Formula (`search_ontology`):**
  - Lexical signal: `lex = min(1.0, 0.55 * cov_lex + 0.30 * bm25_norm + 0.15 * tri)` combining token coverage (`_lexical_score`), Okapi BM25 (`k1=1.5, b=0.75`), and character 3-gram Jaccard (`_trigram_jaccard`); forced `>= 1.0` on exact normalized key match.
  - Base score: `0.7 * max(0, cos_sim) + 0.3 * lex` (`array('f')` + `math.fsum` dot product) when matching `model_hash` vectors exist; otherwise `lex`.
  - Boosts: `+0.10` for `status == "certified"`, `+0.25` for exact normalized identifier/name/synonym match.
- **Weighted Join Graph (`find_join_path`):** Runs stdlib `heapq` Dijkstra (`_dijkstra_shortest_path`) over `_ont_relationships` with edge weights:
  - `1.0`: `is_default=True` and `status='certified'`
  - `1.2`: `is_default=True` and `status='draft'`
  - `2.0`: `is_default=False` and `status='certified'`
  - `2.2`: `is_default=False` and `status='draft'`
  Flags `fanout_risk = True` whenever any step traverses an edge in `one_to_many` direction or lands on a non-unique target join column.
- **Answerability Gate (`check_answerable`):** Scores requested domain concepts against Terms, Attributes, and Metrics; marks concepts with score `>= 0.35` as `covered` and returns `coverage_ratio`.

### 4.5 Five-Layer SQL Guardrail Pipeline (`store.py`, `guardrails.py`, `budget.py`)
1. **Single-Statement Lexical Gate (`ensure_single_select`):** Strips SQL `--` and `/* ... */` comments and quoted literals, rejects internal `;` statement separators, and requires leading keyword `SELECT` or `WITH`.
2. **C-Level Authorizer & Plan Inspection (`inspect_sql`):** Opens SQLite in `?mode=ro` mode, attaches `_make_readonly_authorizer` allowing only `{SQLITE_SELECT, SQLITE_READ, SQLITE_FUNCTION, SQLITE_RECURSIVE}`, denies `sqlite_*` and `_*` internal tables, runs `EXPLAIN` and `EXPLAIN QUERY PLAN`, and captures exact `(table, column)` reads and SQL function names. Appends `difflib` close-match suggestions on table/column typos.
3. **Session Retrieval-Scope Gate (`validate_sql`):** When invoked through `FastMCP` (or CLI with `--retrieved-tables`), blocks queries referencing any physical table not previously surfaced in the session via `search_ontology`, `get_term`, `get_metric`, or `find_join_path` (`blocked_reason: "unretrieved_tables"`).
4. **3-Pass Join-Fanout Detector (`_check_join_fanout`):** Inspects outer-query tokens (skipping pre-aggregated `WITH` CTE definitions). Blocks (`blocked_reason: "fanout_warning"`) unless `allow_warnings=True` when the outer query joins `>= 2` physical tables, computes a non-`DISTINCT` aggregate (`SUM`, `AVG`, `COUNT`, `TOTAL`), and joins a table on a non-unique key (`is_unique == False` or `distinct_ratio < 1.0`) while aggregating `COUNT(*)` or columns from another table.
5. **3-Tier Metric Provenance & 0-Row Filter Probe (`run_sql`):**
   - Classifies compiled metrics into `executed` (`norm_sql` exact/substring match), `referenced` (`metric.tables <= query.tables` and all `metric.where_clauses` present in `query.where`), or `retrieved` (viewed via `get_metric` in session but not used in SQL).
   - Caps row fetch at `limit <= 200` (`fetchmany(limit + 1)`), truncates cell strings `> 200` chars, probes `COLLATE NOCASE` / sample values / `MIN`–`MAX` when a `WHERE` query returns `0` rows (`blocked_reason: "empty_result_probe"`), and fits the final JSON payload inside `8,000` characters (`budget.fit`).

---

## 5. Public Interfaces: Pure-Stdlib `StdioMCPServer` Tools & CLI Subcommands

### 5.1 Curated 9-Tool `StdioMCPServer` (`mcp_stdio.py`, `mcp_server.py`)
All 9 tools carry `ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)` over JSON-RPC 2.0 `stdio` transport (`initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`):
1. `list_workspaces()`
2. `check_answerable(workspace, concepts)`
3. `search_ontology(workspace, query, kinds=None, certified_only=False, limit=10)` *(registers surfaced tables & metrics in session)*
4. `get_term(workspace, term)` *(registers term tables & metrics in session)*
5. `find_join_path(workspace, source, target)` *(registers path tables in session; surfaces `confidence`, `evidence_summary`, `repair_sql_hint`)*
6. `get_metric(workspace, metric)` *(registers metric & its tables in session)*
7. `validate_sql(workspace, sql)` *(enforces session retrieval scope)*
8. `run_sql(workspace, sql, allow_warnings=False, limit=100)` *(enforces retrieval scope, fanout gate, 0-row probe, and 8k char budget)*
9. `explain_relationships(workspace, table_or_term=None, decision=None)` *(surfaces `_catalog_fk_decisions` xAI ledger and registers referenced tables in session)*

### 5.2 CLI Subcommands (`python -m ontology_engine [--local-dir DIR] <cmd>`)
- **Build / Curate Lifecycle:** `ingest`, `ingest-priors`, `profile`, `explain`, `scaffold`, `compile`, `embed`, `export-ossie`
- **Explore / Query Lifecycle:** `workspaces`, `check-answerable`, `search`, `term`, `join-path`, `metric`, `validate-sql`, `sql`
- **MCP Transport:** `serve-mcp`

---

## 6. Verification & Benchmark Suite (`tests/`, `scripts/benchmark_v03.py`)
- `tests/test_ingest_and_store.py` — Budget truncation, slug confinement, leading-zero CSV preservation, SHA-256 idempotency, Excel banner-row skipping, multi-format ingestion, and C-level authorizer write/internal-table blocking.
- `tests/test_profiler_and_fk.py` — Column stats, date format detection, versioned term-family grouping, cross-copy FK blocking, dense short-integer guard, and tiny-domain guard.
- `tests/test_compiler_and_ossie.py` — Non-destructive YAML re-scaffold preserving human `certified` items/metrics, atomic rollback on invalid metric SQL, and 3-file OSSIE export warnings.
- `tests/test_search_and_joins.py` — Hybrid vector/lexical search, `certified` ranking boost, multi-hop `many_to_one` vs. `one_to_many` fanout path detection, and `check_answerable` coverage ratio.
- `tests/test_guardrails_and_mcp.py` — SQL normalization, `WHERE` predicate extraction, join-fanout blocking vs. safe CTE pre-aggregation, 0-row `COLLATE NOCASE` filter probing, 3-tier metric provenance, typo suggestions, CLI exit codes, and end-to-end 9-tool MCP session retrieval gating.
- `tests/test_zero_dep_and_security.py` — End-to-end pipeline under `sys.meta_path` third-party import blocking, XXE/zip-bomb/`<rPh>`/date1904/sparse-cell `.xlsx` tests, `miniyaml` tag/anchor/alias/merge rejection, `mcp_stdio` wire protocol + optional `.parquet` guard, and `_verify_safe_model_dir` pre-load model security tests.
- `tests/test_priors_diagnostics_and_xai.py` — DDL + View role-playing tie-breaking, broken-join probes `T2`..`T5`, `rejected` decision trace logging, MCP `explain_relationships` + `design-system` xAI HTML verification, and end-to-end pure-stdlib blocking check.
- `scripts/benchmark_v03.py` — Live 6-scenario ablation suite (`B0` Naive Overlap vs. `B1` v0.2.0 vs. `B2` v0.3.0) + `--external-sqlite-dir` corpus adapter, generating `dist/benchmark-v0.3.0.html` and `dist/sample-xai-v0.3.0.html`.
