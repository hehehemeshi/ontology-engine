# Ontology Engine (`ontology-engine` v0.3.0)

Pure-Python (`>= 3.11`) **zero-LLM, prior-informed & explainable (`xAI`) ontology compiler and guardrailed read-only SQL MCP `stdio` server** with only **2 declared dependencies** (`pyarrow>=26.0.1` and `sentence-transformers>=6.3.0`) and a **single-file pure-stdlib `.pyz` runtime (`bin/ontology-engine.pyz`)** that executes cleanly under `python -I` even when optional packages are absent.

> **Cài đặt & cắm MCP:** đọc [HOW-TO-INSTALL.html](HOW-TO-INSTALL.html) (hoặc [HOW-TO-INSTALL.md](HOW-TO-INSTALL.md)) trước. Lưu ý luôn đặt `ONTOLOGY_ENGINE_LOCAL_DIR` để AI thấy đúng kho dữ liệu.

## Key Capabilities

- **2-Package Core + Pure-Stdlib `.pyz` Fallback (`bin/ontology-engine.pyz`)**: Eliminated `mcp`, `openpyxl` (`defusedxml`), `pyyaml`, `pandas`, `networkx`, and `numpy` via pure Python `>= 3.11` Standard Library modules (`xlsx_reader.py`, `miniyaml.py`, `mcp_stdio.py`, `heapq` Dijkstra, `array('f')` + Okapi BM25). Declares `pyarrow>=26.0.1` and `sentence-transformers>=6.3.0` in `pyproject.toml`, while keeping runtime stdlib fallbacks so `.pyz` runs in isolated mode (`python -I -B`) without site-packages.
- **Static Metadata Priors (`priors.py`) & SQL Server Read-Only Extraction Kit (`docs/DATA_EXTRACTION_GUIDE.md`)**: Deterministically parses `.sql` DDL (`PRIMARY KEY`, `FOREIGN KEY`, `ALTER TABLE`, `COMMENT ON`, `sp_addextendedproperty`), Views & Stored Procedures (`JOIN ... ON` alias resolution + join frequency mining), and CSV/TSV/XLSX/JSON data dictionaries—zero SQL execution, zero live DB credentials required.
- **4-Stage Multi-Evidence FK Profiler & 5-Probe Join Repair Diagnostics (`profiler.py`, `diagnostics.py`)**: Combines empirical containment/row-match/fanout (`C_raw`, `M_raw`, `F_raw`) with prior frequency/DDL confidence scoring, resolves role-playing FKs (`sales_emp_id` vs `approver_emp_id`) by SQL join frequency, rescues dirty joins via 5 non-destructive probes (`T1 type_and_trim_case`, `T2 strip_leading_zeros`, `T3 strip_code_prefix`, `T4 composite_key_fanout_fix`, `T5 stale_extract_audit`), logs every `selected` / `needs_repair` / `rejected` reason into `_catalog_fk_decisions`, and exports standalone `design-system` HTML xAI reports (`explain --html`).
- **Read-Only Multi-Format Ingestion (`ingest.py`, `xlsx_reader.py`)**: Pure-stdlib OpenXML `.xlsx`/`.xlsm` reader with pre-parse `<!DOCTYPE`/`<!ENTITY` XXE/Billion-Laughs blocking and zip-bomb decompression limits (`<= 2,000` entries, `<= 256 MiB`, `<= 200:1` ratio), `.csv`/`.tsv`, `.json`/`.jsonl`, `.sqlite`/`.db` (`?mode=ro`), plus lazy `pyarrow` `.parquet` ingestion, SHA-256 idempotency, leading-zero preservation, and enterprise Excel header-row detection.
- **Non-Destructive Scaffold & Atomic Compiler (`miniyaml.py`, `schema.py`, `compiler.py`)**: Pure-stdlib safe YAML 1.2 subset parser/emitter (rejecting tags, anchors, aliases, and merge keys; plus `.json` and `tomllib` `.toml` support) with prior-enriched descriptions/roles, role-playing `is_default` tie-breaking, atomic `_ont_*` compilation, and 3-file **OSSIE** export.
- **Hardened Offline Vector + BM25 Search & Dijkstra Join Graph (`search.py`)**: Pure-stdlib Okapi BM25 (`k1=1.5, b=0.75`) + char 3-gram Jaccard + offline `array('f')` vector cosine scoring, pre-load `_verify_safe_model_dir()` model safety checks, `heapq` Dijkstra join pathfinding with `fanout_risk` detection and relationship `confidence` / `evidence_summary`, and `check_answerable` concept coverage scoring.
- **C-Level Read-Only SQL & Guardrails (`store.py`, `guardrails.py`)**: Every SQL query runs through SQLite `set_authorizer` (`SELECT`/`READ`/`FUNCTION` only, internal `_meta_*`/`_catalog_*`/`_prior_*`/`_ont_*` tables denied), retrieval-scope gating, 3-pass join-fanout detection, 3-tier metric provenance, `draft` disclosure, 0-row literal filter probing, and hard `8000`-char JSON budgeting (`budget.py`).
- **Curated 9-Tool Stdio MCP Server (`mcp_stdio.py`, `mcp_server.py`)**: Pure-stdlib JSON-RPC 2.0 `stdio` server exposing `list_workspaces`, `check_answerable`, `search_ontology`, `get_term`, `find_join_path`, `get_metric`, `validate_sql`, `run_sql`, and `explain_relationships` with read-only `ToolAnnotations`.

## Architecture

```
Source Files (.xlsx/.csv/.parquet/.sqlite) + Optional Static Priors (.sql/.csv/.xlsx/.json)
        │
        ▼  ingest -> ingest-priors -> profile (4-Stage + T1..T5) -> explain -> scaffold -> compile -> embed
Confined SQLite Workspace (.local/workspaces/<slug>/store.sqlite3) [14 internal tables]
  ├── Data tables + _meta_sources + _prior_* (3 tables) + _catalog_* (4 tables incl. _catalog_fk_decisions)
  └── _ont_meta, _ont_terms, _ont_attributes, _ont_relationships (+confidence/evidence/hint), _ont_metrics, _ont_vectors
        │
        ▼
9-Tool Pure-Stdlib MCP Stdio Server / 17-Command CLI / Single-File ontology-engine.pyz
```

## Quickstart CLI & Installation

### Option A: Standard Package Install (`pyarrow>=26.0.1` + `sentence-transformers>=6.3.0`)
```powershell
python -m pip install -e .
python -B -m unittest discover -s tests -p "test_*.py" -v
```

### Option B: Zero-Install Isolated `.pyz` Execution (`python -I`)
```powershell
# Runs 100% on stdlib even when site-packages are excluded (-I):
python -I -B bin/ontology-engine.pyz ingest demo path/to/data.xlsx
python -I -B bin/ontology-engine.pyz ingest-priors demo path/to/priors_dir
python -I -B bin/ontology-engine.pyz profile demo
python -I -B bin/ontology-engine.pyz explain demo --html .local/workspaces/demo/xai.html
python -I -B bin/ontology-engine.pyz scaffold demo .local/workspaces/demo/ontology.yaml
python -I -B bin/ontology-engine.pyz compile demo .local/workspaces/demo/ontology.yaml
python -I -B bin/ontology-engine.pyz workspaces
python -I -B bin/ontology-engine.pyz check-answerable demo customers orders
python -I -B bin/ontology-engine.pyz search demo "order amount"
python -I -B bin/ontology-engine.pyz join-path demo orders customers
python -I -B bin/ontology-engine.pyz sql demo "SELECT COUNT(*) AS n FROM orders"
python -I -B bin/ontology-engine.pyz export-ossie demo .local/workspaces/demo/ossie
python -I -B bin/ontology-engine.pyz serve-mcp
```

## Live Ablation Benchmark & Developer xAI Artifacts

- Run the live 6-scenario SQLite benchmark (`B0` Naive Overlap vs. `B1` v0.2.0 vs. `B2` v0.3.0 Strict & Full):
  ```powershell
  python -B scripts/benchmark_v03.py
  ```
- Latest measured overall Tier 1 scores: `B0` **61.9% F1** (FP=11) -> `B1 v0.2.0` **83.9% F1** (`Role-Playing Top-1 = 0.0%`, `Broken-Join Recovery = 0.0%`) -> `B2 v0.3.0 Strict` **83.9% F1** (**100.0% Role-Playing Top-1**, `FP=0`) -> `B2 v0.3.0 Full (selected + needs_repair)` **97.3% F1** (**100.0% Recall**, **100.0% Broken-Join Recovery**, **100.0% FP Rejection**).
- Reports: [Benchmark Results HTML](docs/BENCHMARK_RESULTS_V03.html) | [Sample Enterprise xAI Report HTML](docs/SAMPLE_XAI_REPORT.html)

## MCP Client Configuration Snippet

```json
{
  "mcpServers": {
    "ontology-engine": {
      "command": "python",
      "args": ["-I", "-B", "/path/to/ontology-engine.pyz", "serve-mcp"]
    }
  }
}
```

## Documentation & Playbooks

- **[Concept Layer Guide (Interactive Bilingual HTML)](docs/CONCEPT_OVERVIEW.html)** — Intuitive visual walkthrough of the Concept Layer, the 4 Ontology building blocks, Draft-vs-Certified human trust loop, and 4 runtime safety scenarios (`English` / `Tiếng Việt`).
- **[Detailed Implementation Specification (Interactive HTML)](docs/IMPLEMENTATION_SPEC.html)** — Standalone, searchable engineering specification covering all source/build modules, 14-table DDL, 4-stage multi-evidence algorithms, 5-layer SQL guardrail pipeline, 9 MCP tools, and ZIP manifest.
- **[v0.3.0 Architecture Plan & Algorithm Deep-Dive (HTML)](docs/PLAN_V03.html)** — Complete v0.3.0 design plan, 4-stage FK scoring math, end-to-end packet trace, and benchmark protocol.
- **[v0.3.0 Live Benchmark & Ablation Report (HTML)](docs/BENCHMARK_RESULTS_V03.html)** — Measured `B0` vs. `B1` (`v0.2.0`) vs. `B2` (`v0.3.0`) results across 6 enterprise scenarios.
- **[Sample Enterprise xAI Diagnostic Report (HTML)](docs/SAMPLE_XAI_REPORT.html)** — Interactive explainability ledger showcasing `selected`, `needs_repair` (`T1..T5` repair SQL hints), and `rejected` guard decisions.
- **[SQL Server Read-Only Data & Metadata Extraction Guide](docs/DATA_EXTRACTION_GUIDE.md)** + [T-SQL Extract Kit](docs/sql/sqlserver_readonly_extract_kit.sql) — Safe read-replica `SELECT`-only extraction templates for DDL, Views/Procs, extended properties, and Anchor Sampling.
- [Implementation Specification (Markdown)](docs/IMPLEMENTATION_SPEC.md) — Concise Markdown architecture, schema, algorithm thresholds, and verification reference.
- [Package & Supply-Chain Security Report](docs/PACKAGE_SECURITY_REPORT.md) — `pyarrow>=26.0.1` + `sentence-transformers>=6.3.0` dependency audit, `_verify_safe_model_dir()` guards, and stdlib elimination matrix.
- [Pure-Python v0.2 Blueprint](docs/PURE_PYTHON_V02_BLUEPRINT.md) — Stdlib replacement architecture (`xlsx_reader.py`, `miniyaml.py`, `mcp_stdio.py`, BM25/`heapq`).
- [SQL Organization & Database Onboarding Template](docs/SQL_AND_DB_ONBOARDING_TEMPLATE.md) — Standard SQL header contracts, 1-CTE-per-grain anti-fanout conventions, 3-tier progressive disclosure database card, and Day-1 golden reconciliation checklist.
