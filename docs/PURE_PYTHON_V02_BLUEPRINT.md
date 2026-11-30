# Blueprint: Zero-Dependency Pure-Python `ontology-engine` v0.2

**Goal:** Rebuild `ontology-engine` so its core runtime, test suite, CLI, and 8-tool MCP `stdio` server run on **100% Python `>= 3.11` Standard Library (`0` required `pip` packages)**—eliminating external CVE churn, multi-hundred-MB C/ML wheels, breaking SDK upgrades, and IT package-approval bottlenecks when sharing via Google Drive.

> **Why This Matters for Drive Distribution:** With zero third-party dependencies, the entire engine also compiles via stdlib `zipapp` into a **single ~50 KB `ontology-engine.pyz` file**. Any colleague with bare Python `>= 3.11` can run `python ontology-engine.pyz ingest ...` or `python ontology-engine.pyz serve-mcp` immediately—**zero `pip install`, zero virtualenv setup, zero internet access.**

---

## 1. Dependency Elimination Map (`7 Required Packages -> 0`)

| v0.1 External Package (and Transitive Bloat) | Why v0.1 Used It | v0.2 Pure-Python (`stdlib`) Replacement | Security & Footprint Gain |
| :--- | :--- | :--- | :--- |
| **`mcp`** *(+25 transitive pkgs: `pydantic`, `httpx`, `starlette`, `uvicorn`, `anyio`)* | 8-tool `FastMCP` `stdio` server | **`mcp_stdio.py`** (~140 LOC using `sys.stdin`, `sys.stdout`, `json`) implementing JSON-RPC 2.0 MCP `stdio` (`initialize`, `ping`, `tools/list`, `tools/call`) | Eliminates HTTP/ASGI/OAuth attack surface (`CVE-2025-66416`) and `mcp 1.x -> 2.x` breaking renames. |
| **`openpyxl` + `defusedxml`** | `.xlsx` / `.xlsm` workbook ingestion | **`xlsx_reader.py`** (~160 LOC using `zipfile` + streaming `xml.etree.ElementTree.iterparse`) with pre-parse `<!DOCTYPE`/`<!ENTITY` blocker & decompression byte ceiling | Native protection against both **XXE / Billion Laughs** and **ZIP bombs** in pure stdlib. |
| **`pandas`** | `read_csv()` / `read_tsv()` & DataFrame grid | **`stdlib csv.reader` + `io.TextIOWrapper`** (`utf-8-sig` BOM-aware streaming reader) | Zero `NaN` silent coercion, zero `pandas 3.0` `str`-dtype churn, ~80 MB wheel removed. |
| **`networkx`** | Single `nx.shortest_path()` call in `find_join_path` | **35-line deterministic `heapq` Dijkstra** in `search.py` with `(weight, hops, path)` tie-breaking | Identical optimal paths with zero external graph library. |
| **`numpy`** | Cosine dot-product & L2 norm over `<10k` ontology rows | **`stdlib array('f')` + `math.sqrt` / `math.fsum`**, paired with **BM25 + char 3-gram Jaccard** lexical scorer | `<5 ms` search latency; strong typo/synonym recall without ~35 MB C wheel. |
| **`pyyaml`** | Reading/writing `ontology.yaml` & 3 OSSIE YAML files | **`miniyaml.py`** (~180 LOC safe indentation-based YAML 1.2 subset parser/emitter + `json` / `tomllib` support) | Rejects `!!python` tags, anchors (`&`), and alias bombs (`*`) by construction (`CWE-502` immune). |
| **`pyarrow`** | `.parquet` ingestion | **Optional lazy plugin** (`try: import pyarrow.parquet` only when a `.parquet` file is passed) | Removes ~110 MB C++ Arrow/Brotli wheel (`CVE-2026-25087`) from required installs; CSV/TSV/XLSX/SQLite/JSONL work out-of-the-box. |
| **`pytest` & `setuptools`** | Test runner & build | **`stdlib unittest`** + **`stdlib zipapp`** (`dist/ontology-engine.pyz`) | Zero dev/build installs needed on target host. |

---

## 2. Module Specifications (`src/ontology_engine/`)

1. **`xlsx_reader.py` (Replaces `openpyxl` + `defusedxml`):**
   - Opens `.xlsx`/`.xlsm` read-only via `zipfile.ZipFile`; enforces `MAX_ENTRIES = 2000`, `MAX_UNCOMPRESSED_BYTES = 256 MiB`, and compression-ratio guard (`<= 200x` above 1 MiB).
   - Scans raw XML entry streams for `<!DOCTYPE` or `<!ENTITY` before/during `ET.iterparse`, blocking XXE & Billion Laughs (`CWE-611`, `CWE-776`).
   - Decodes `xl/workbook.xml`, `xl/_rels/workbook.xml.rels`, `xl/sharedStrings.xml`, `xl/styles.xml` (Excel serial dates for `1900` and `1904` systems), and sparse cell coordinates (`A1`, `AA10`).
2. **`miniyaml.py` (Replaces `pyyaml`):**
   - Parses JSON-subset YAML via `json.loads` and indentation-based block YAML (`key: val`, `- item`, inline `- key: val`, `|` / `>` multiline SQL strings), rejecting `!` tags, `&` anchors, and `*` aliases.
   - Emits deterministic, human-readable block YAML (`safe_dump`).
3. **`mcp_stdio.py` (Replaces `mcp` SDK):**
   - Pure-stdlib JSON-RPC 2.0 `stdio` transport supporting `initialize`, `notifications/initialized`, `ping`, `tools/list` (with `inputSchema` + `annotations`), and `tools/call`.
4. **`search.py` (Replaces `networkx` + `numpy`):**
   - Okapi BM25 (`k1=1.5, b=0.75`) + character 3-gram Jaccard lexical ranker, `array('f')` / `math` cosine similarity for optional vectors, and `heapq` Dijkstra join pathfinder.
5. **`scripts/build_release.py`:**
   - Compiles `dist/ontology-engine.pyz` via stdlib `zipapp` and packages `dist/ontology-engine-v0.2.0.zip`, verified under `python -I` (isolated stdlib-only mode) and a `sys.meta_path` third-party import blocker.
