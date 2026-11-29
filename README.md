# Ontology Engine (`ontology-engine` v0.1)

Zero-LLM, data-verified ontology compiler and guardrailed read-only SQL `FastMCP` server.

## Key Capabilities

- **Read-Only Multi-Format Ingestion (`ingest.py`)**: SHA-256 idempotent ingestion of `.xlsx`/`.xlsm`, `.csv`/`.tsv`, `.parquet`, and `.sqlite`/`.db` files into confined SQLite workspaces under `.local/workspaces/<slug>/store.sqlite3`. Preserves leading-zero codes and detects enterprise Excel header rows.
- **Deterministic Profiler & FK Verifier (`profiler.py`)**: Computes cardinality, `distinct_ratio`, `is_unique`, `is_key_candidate`, min/max, deterministic sample values, date formats, version/archive **term families**, and data-confirmed foreign key candidates (`>=80%` containment + live `JOIN` verification, with dense short-integer and cross-copy guards).
- **Non-Destructive Scaffold & Atomic Compiler (`schema.py`, `compiler.py`)**: Scaffolds `status: draft` `ontology.yaml`, merges new discoveries without overwriting human `certified` items or custom metrics, validates every table/column/join/metric SQL, and atomically compiles into `_ont_*` tables. Supports 3-file **OSSIE** export (`semantic_model.yaml`, `ontology.yaml`, `mapping.yaml`).
- **Hybrid Search & Join Graph (`search.py`)**: Offline-only vector indexing (optional local Granite embeddings with automatic deterministic lexical fallback), `networkx` shortest-path join discovery with default/certified edge preference and fanout risk detection, and `check_answerable` concept coverage scoring.
- **C-Level Read-Only SQL & Guardrails (`store.py`, `guardrails.py`)**: Every SQL query runs through SQLite `set_authorizer` (`SELECT`/`READ`/`FUNCTION` only, internal `_meta_*`/`_catalog_*`/`_ont_*` tables denied), retrieval-scope gating, join-fanout detection, 3-tier metric provenance (`executed`, `referenced`, `retrieved`), `draft` disclosure, 0-row literal filter probing, and hard `8000`-char JSON budgeting (`budget.py`).
- **Curated 8-Tool FastMCP Server (`mcp_server.py`)**: Exposes `list_workspaces`, `check_answerable`, `search_ontology`, `get_term`, `find_join_path`, `get_metric`, `validate_sql`, and `run_sql` with read-only `ToolAnnotations`.

## Architecture

```
Source Files (.xlsx/.csv/.parquet/.sqlite) [read-only]
        │
        ▼  ingest -> profile -> scaffold -> (human review) -> compile -> embed
Confined SQLite Workspace (.local/workspaces/<slug>/store.sqlite3)
  ├── Data tables + _meta_sources + _catalog_*
  └── _ont_terms, _ont_attributes, _ont_relationships, _ont_metrics, _ont_vectors
        │
        ▼
8-Tool FastMCP Server / CLI (retrieval-scope + fanout + authorizer + budget gates)
```

## Quickstart CLI

Run from the repository root with `PYTHONPATH=src` (or `C:/Users/PC/miniconda3/python.exe`):

```powershell
# 1. Ingest & profile
python -m ontology_engine ingest demo path/to/data.xlsx
python -m ontology_engine profile demo

# 2. Scaffold draft ontology.yaml, review, and compile
python -m ontology_engine scaffold demo .local/workspaces/demo/ontology.yaml
python -m ontology_engine compile demo .local/workspaces/demo/ontology.yaml

# 3. Search, inspect join paths, and run guardrailed SQL
python -m ontology_engine workspaces
python -m ontology_engine check-answerable demo customers orders
python -m ontology_engine search demo "order amount"
python -m ontology_engine join-path demo orders customers
python -m ontology_engine sql demo "SELECT COUNT(*) AS n FROM orders"

# 4. Export OSSIE bundle or launch FastMCP stdio server
python -m ontology_engine export-ossie demo .local/workspaces/demo/ossie
python -m ontology_engine serve-mcp
```

## MCP Client Configuration Snippet

```json
{
  "mcpServers": {
    "ontology-engine": {
      "command": "C:/Users/PC/miniconda3/python.exe",
      "args": ["-m", "ontology_engine", "serve-mcp"],
      "env": {
        "PYTHONPATH": "D:/_PARA/Claude/projects/ontology-engine/src"
      }
    }
  }
}
```
