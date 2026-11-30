# Dependency & Supply-Chain Security Report (`ontology-engine` v0.3.0)

**Assessment Date:** 2026-11-30  
**Scope:** Security posture of `ontology-engine` **v0.3.0** (`pyproject.toml` `[project.dependencies]`: `pyarrow>=26.0.1`, `sentence-transformers>=6.3.0` + single-file stdlib `bin/ontology-engine.pyz` fallback under `python -I`).

---

## 1. Executive Risk Summary

In **v0.3.0** (building on the pure-stdlib **v0.2.0** baseline), `ontology-engine` keeps zero external runtime dependencies beyond its two lazy-loaded optional pillars (`pyarrow>=26.0.1` and `sentence-transformers>=6.3.0`) while adding **static non-executing SQL/Dictionary Prior Ingestion (`priors.py`)** and **5-Probe Join Repair Diagnostics & Developer xAI HTML Export (`diagnostics.py`)** using 100% Python `>= 3.11` Standard Library code. Five heavy/high-churn runtime dependency trees (`mcp` + 25 ASGI/HTTP packages, `openpyxl` + `defusedxml`, `pyyaml`, `pandas`, `networkx`, and `numpy`) remain completely eliminated, so `bin/ontology-engine.pyz` runs cleanly under `python -I -B`:

| Dependency / Mode | Version Pin (`pyproject.toml`) | Risk Tier | Vulnerability Coverage & Enforced Code Controls |
| :--- | :--- | :---: | :--- |
| **`pyarrow`** | `>= 26.0.1` *(Apache-2.0)* | **WATCH** | Covers `CVE-2026-25087` (Arrow C++ Use-After-Free in `15.0.0..23.0.0`, patched in `23.0.1`) and `CVE-2026-111497` (bundled Brotli patched in `26.0.1`). Lazy-imported solely in `ingest.py:_ingest_parquet()` when `.parquet` is ingested; raises `RuntimeError` if absent without blocking CSV/Excel/JSON/SQLite. Never calls `cloudpickle` or custom `PyExtensionType`. |
| **`sentence-transformers`** *(+ `transformers>=5.3.0`, `safetensors>=0.7.0`, `torch`)* | `>= 6.3.0` *(Apache-2.0; `torch` BSD-3-Clause)* | **WARNING** | Addresses `CVE-2026-68770` (`trust_remote_code=False` bypass via `modules.json` custom class loading) and `transformers` `CVE-2026-4372` (`< 5.3.0` config injection via `_attn_implementation_internal` / `auto_map`). `search.py:_verify_safe_model_dir()` runs **before** instantiating `SentenceTransformer(..., local_files_only=True, trust_remote_code=False)` and raises `SecurityBoundaryError` if any `.py`/`.pkl`/`.pickle`/`.bin`/`.pt` file or symlink exists, `config.json` contains `auto_map` or `_attn_implementation_internal`, or `modules.json` specifies any type outside `sentence_transformers.models.*`. Always locks `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1`; gracefully falls back to pure-stdlib Okapi BM25 + 3-gram search if absent or rejected. |
| **Pure-Stdlib `.pyz` Mode (`python -I -B`)** | **0 external packages** (Python `>= 3.11` stdlib) | **NORMAL** | Covers `.xlsx`/`.xlsm`, `.csv`/`.tsv`, `.json`/`.jsonl`, `.sqlite`/`.db`, static DDL/View/Proc & Data Dictionary priors (`priors.py`), 4-stage FK profiling & `T1..T5` repair probes (`diagnostics.py`), YAML/JSON/TOML ontology compile, OSSIE export, BM25 + `heapq` search, 5-layer SQL guardrails, standalone xAI HTML export, and 9-tool JSON-RPC 2.0 `stdio` MCP server with zero third-party site-packages. |

---

## 2. Eliminated External Dependencies & Mitigated Attack Surfaces

| Former v0.1 Dependency | Former Advisories / Risks | v0.2 Pure-Stdlib Replacement | Security Outcome |
| :--- | :--- | :--- | :--- |
| **`mcp`** *(+ HTTP/ASGI tree)* | `CVE-2025-66416`, `CVE-2025-53366`, v1->v2 `FastMCP`->`MCPServer` churn | `src/ontology_engine/mcp_stdio.py` (JSON-RPC 2.0 `stdio`) | **0 external HTTP/ASGI wheels**; zero TCP sockets |
| **`openpyxl` + `defusedxml`** | `CWE-776` Billion Laughs XML DoS if `defusedxml` missing | `src/ontology_engine/xlsx_reader.py` (`zipfile` + `ET.iterparse`) | Blocks `<!DOCTYPE`/`<!ENTITY`, `>2000` entries, `>256 MiB`, `>200x` ratio |
| **`pyyaml`** | `CWE-502` unsafe constructor RCE if `yaml.load` called | `src/ontology_engine/miniyaml.py` (+ `json`, `tomllib`) | Rejects `!`/`!!` tags, `&` anchors, `*` aliases, `<<:` merges |
| **`pandas`** | ~80 MB wheel, `pandas 3.0` `str` dtype churn | `csv.reader`, `json`, `sqlite3`, `xlsx_reader` | Streaming BOM-aware CSV/JSONL without `NaN`/dtype surprises |
| **`networkx`** | Graph dependency for shortest-path query | `heapq` Dijkstra in `src/ontology_engine/search.py` | Deterministic `(cost, hops, path)` tie-breaking |
| **`numpy`** | ~35 MB C wheel, `numpy 2.0.x` EOL, `np.load` pickle risk | `array('f')` + `math.fsum` + BM25 + char 3-gram Jaccard | Typo-resilient offline search in pure stdlib |
| **`pytest`** | `CVE-2025-71176` (`/tmp/pytest-of-{user}` symlink risk on UNIX) | `unittest` (stdlib) | Full test suite runs on bare Python stdlib |

---

## 3. Core Stdlib Hardening Controls

1. **Archive & XML Security (`xlsx_reader.py`):** Opens `.xlsx`/`.xlsm` read-only, limits archive entry count (`<= 2000`), enforces `<= 256 MiB` cumulative uncompressed read limit and `<= 200x` compression ratio above `1 MiB`, and scans raw bytes for `<!doctype` / `<!entity` before XML parsing.
2. **Pre-Load Model Directory Verification (`search.py:_verify_safe_model_dir`):** Enforces `.safetensors`-only weights (rejects `.py`, `.pkl`, `.pickle`, `.bin`, `.pt`, and symlinks), rejects `config.json` containing `auto_map` or `_attn_implementation_internal`, and restricts `modules.json` `"type"` fields strictly to `sentence_transformers.models.*`.
3. **Safe Serialization (`miniyaml.py`):** Rejects YAML tags, anchors, aliases, and merge keys; preserves leading-zero string identifiers (`'007'`); supports JSON and stdlib `tomllib` (`.toml`) in `schema.py`.
4. **SQLite Authorizer & Path Confinement (`store.py`, `guardrails.py`):** Enforces slug regex, rejects `..` traversal / symlinks / NTFS junctions (`assert_safe_path`), opens queries via `?mode=ro` with C-level `set_authorizer`, blocks `_meta_*`/`_catalog_*`/`_prior_*`/`_ont_*`/`sqlite_*`, enforces MCP retrieval scope, outer-query join-fanout checks, 0-row probes, and `8,000`-char JSON output limits.
5. **Static Non-Executing Prior & Safe HTML Controls (`priors.py`, `diagnostics.py`):** `.sql` DDL, Views, and Stored Procedures are parsed exclusively with static regex scanners (zero `executescript()` or external DB connections). All dynamic database/prior/sample strings injected into `export_xai_html()` pass strictly through `html.escape(..., quote=True)`.

---

## 4. Recommended Installation & Verification Commands

### Profile A: Full Install (`pyarrow>=26.0.1` + `sentence-transformers>=6.3.0`)
```powershell
python -m pip install "pyarrow>=26.0.1" "sentence-transformers>=6.3.0" "transformers>=5.3.0" "safetensors>=0.7.0"
python -m pip install --no-build-isolation --no-deps -e .
python -B -m unittest discover -s tests -p "test_*.py" -v
```

### Profile B: Zero-Install Isolated Single-File `.pyz` Execution (`python -I -B`)
```powershell
# Runs on bare Python >= 3.11 without pip or site-packages:
python -I -B bin/ontology-engine.pyz workspaces
python -I -B bin/ontology-engine.pyz ingest demo path/to/data.xlsx
python -I -B bin/ontology-engine.pyz serve-mcp
```

---

## 5. License Compliance Summary
- **`ontology-engine` v0.3.0:** Apache-2.0 (`pyproject.toml` `dependencies`: `pyarrow>=26.0.1` Apache-2.0, `sentence-transformers>=6.3.0` Apache-2.0; transitive `transformers`/`safetensors` Apache-2.0, `torch` BSD-3-Clause; Python stdlib PSF-2.0).
