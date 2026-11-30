"""Pure-stdlib hybrid BM25/trigram/offline-vector search, Dijkstra join pathfinder, and coverage checks."""
from __future__ import annotations

from array import array
from contextlib import closing
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Sequence

from .budget import fit
from .store import (
    SecurityBoundaryError,
    connect_readonly,
    connect_rw,
    load_catalog,
    quote_ident,
    resolve_local_dir,
    workspace_db_path,
)

TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall((text or "").lower())


def _norm_ident(text: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", (text or "").strip().lower()).strip("_")


def _trigrams(text: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()
    if not cleaned:
        return set()
    padded = f" {cleaned} "
    if len(padded) < 3:
        return {padded}
    return {padded[i : i + 3] for i in range(len(padded) - 2)}


def _trigram_jaccard(a: str, b: str) -> float:
    ta = _trigrams(a)
    tb = _trigrams(b)
    if not ta or not tb:
        return 0.0
    union = len(ta | tb)
    return (len(ta & tb) / union) if union else 0.0


def _normalize_vec(raw_vals: Sequence[float]) -> array:
    vec = array("f", (float(x) for x in raw_vals))
    norm = math.sqrt(math.fsum(x * x for x in vec))
    if norm > 0.0:
        inv = 1.0 / norm
        for i in range(len(vec)):
            vec[i] *= inv
    return vec


def _dot_vec(a: Sequence[float], b: Sequence[float]) -> float:
    return math.fsum(float(x) * float(y) for x, y in zip(a, b))


def _find_local_model_dir(base_dir: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    env_cache = os.environ.get("ONTOLOGY_ENGINE_MODEL_CACHE", "").strip()
    if env_cache:
        candidates.append(Path(env_cache))
    candidates.append(resolve_local_dir(base_dir) / "model-cache")
    shared_cache = os.environ.get("ONTOLOGY_ENGINE_SHARED_MODEL_CACHE", "").strip()
    if shared_cache:
        candidates.append(Path(shared_cache))

    for root in candidates:
        if not root.is_dir():
            continue
        if (root / "modules.json").is_file() or (root / "config.json").is_file():
            return root
        for sub in sorted(root.iterdir()):
            if not sub.is_dir():
                continue
            if (sub / "modules.json").is_file() or (sub / "config.json").is_file():
                return sub
            snaps = sub / "snapshots"
            if snaps.is_dir():
                for snap in sorted(snaps.iterdir()):
                    if snap.is_dir() and ((snap / "modules.json").is_file() or (snap / "config.json").is_file()):
                        return snap
    return None


UNSAFE_MODEL_FILE_SUFFIXES = frozenset({".py", ".pkl", ".pickle", ".bin", ".pt"})
FORBIDDEN_MODEL_CONFIG_KEYS = frozenset({"auto_map", "_attn_implementation_internal"})


def _scan_forbidden_config_keys(obj: Any) -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in FORBIDDEN_MODEL_CONFIG_KEYS:
                return str(k)
            hit = _scan_forbidden_config_keys(v)
            if hit is not None:
                return hit
    elif isinstance(obj, list):
        for item in obj:
            hit = _scan_forbidden_config_keys(item)
            if hit is not None:
                return hit
    return None


def _verify_safe_model_dir(model_dir: Path) -> None:
    """Enforce safetensors-only weights and reject config/modules.json code-execution vectors."""
    if not model_dir.is_dir():
        raise SecurityBoundaryError(f"Model directory does not exist: {model_dir}")

    for path in model_dir.rglob("*"):
        if path.is_symlink():
            raise SecurityBoundaryError(f"Symlinks are forbidden in model directory: {path.name}")
        if path.is_file() and path.suffix.lower() in UNSAFE_MODEL_FILE_SUFFIXES:
            raise SecurityBoundaryError(
                f"Unsafe file extension {path.suffix!r} in model directory ({path.name}); only .safetensors weights are permitted."
            )

    cfg_path = model_dir / "config.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise SecurityBoundaryError(f"Invalid model config.json: {exc}") from exc
        bad_key = _scan_forbidden_config_keys(cfg)
        if bad_key is not None:
            raise SecurityBoundaryError(
                f"Forbidden key {bad_key!r} detected in model config.json (CVE-2026-4372 guard)."
            )

    mods_path = model_dir / "modules.json"
    if mods_path.is_file():
        try:
            mods = json.loads(mods_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise SecurityBoundaryError(f"Invalid model modules.json: {exc}") from exc
        if not isinstance(mods, list):
            raise SecurityBoundaryError("Model modules.json must contain a JSON array.")
        for entry in mods:
            if not isinstance(entry, dict):
                raise SecurityBoundaryError("Model modules.json entries must be JSON objects.")
            mtype = str(entry.get("type") or "")
            if not mtype.startswith("sentence_transformers.models."):
                raise SecurityBoundaryError(
                    f"Disallowed module type {mtype!r} in modules.json (CVE-2026-68770 guard)."
                )


def _try_load_offline_embedder(base_dir: str | Path | None = None) -> Any | None:
    model_dir = _find_local_model_dir(base_dir=base_dir)
    if model_dir is None:
        return None
    tmp_dir = resolve_local_dir(base_dir) / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["TEMP"] = str(tmp_dir)
    os.environ["TMP"] = str(tmp_dir)
    try:
        _verify_safe_model_dir(model_dir)
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer(
            str(model_dir),
            local_files_only=True,
            trust_remote_code=False,
        )
        setattr(model, "model_hash", hashlib.sha256(str(model_dir).encode("utf-8")).hexdigest()[:16])
        return model
    except Exception:
        return None


def _embed_texts(embedder: Any, texts: list[str]) -> list[array]:
    raw = embedder.encode(texts)
    raw_list = raw.tolist() if hasattr(raw, "tolist") else list(raw)
    if raw_list and not isinstance(raw_list[0], (list, tuple, array)):
        raw_list = [raw_list]
    return [_normalize_vec(row) for row in raw_list]


def _get_model_hash(embedder: Any) -> str:
    mh = getattr(embedder, "model_hash", None)
    if mh:
        return str(mh)
    name = getattr(embedder, "model_name", None) or type(embedder).__name__
    return hashlib.sha256(str(name).encode("utf-8")).hexdigest()[:16]


def build_vectors(
    workspace: str,
    base_dir: str | Path | None = None,
    embedder: Any | None = None,
) -> dict[str, Any]:
    """Compute and store embeddings for compiled ontology items using an offline or injected embedder."""
    workspace_db_path(workspace, base_dir=base_dir, must_exist=True)
    active_embedder = embedder if embedder is not None else _try_load_offline_embedder(base_dir=base_dir)
    if active_embedder is None:
        return {
            "ok": True,
            "workspace": workspace,
            "lexical_only": True,
            "indexed": 0,
            "reason": "Offline embedding model unavailable; using deterministic lexical + identifier search.",
        }

    with closing(connect_rw(workspace, base_dir=base_dir)) as conn:
        terms = [dict(r) for r in conn.execute("SELECT * FROM _ont_terms ORDER BY id")]
        attrs = [dict(r) for r in conn.execute("SELECT * FROM _ont_attributes ORDER BY id")]
        metrics = [dict(r) for r in conn.execute("SELECT * FROM _ont_metrics ORDER BY id")]

        records: list[tuple[str, str, str]] = []
        for t in terms:
            syns = ", ".join(json.loads(t["synonyms_json"] or "[]"))
            text = f"term {t['name']} ({t['id']}): {t['description']} synonyms: {syns}"
            records.append(("term", t["id"], text))
        for a in attrs:
            text = f"attribute {a['name']} ({a['table_name']}.{a['column_name']}, {a['role']}): {a['description']}"
            records.append(("attribute", a["id"], text))
        for m in metrics:
            text = f"metric {m['name']} ({m['id']}): {m['description']}"
            records.append(("metric", m["id"], text))

        if not records:
            return {
                "ok": True,
                "workspace": workspace,
                "lexical_only": False,
                "indexed": 0,
                "model_hash": _get_model_hash(active_embedder),
            }

        model_hash = _get_model_hash(active_embedder)
        mat = _embed_texts(active_embedder, [r[2] for r in records])

        with conn:
            conn.execute("DELETE FROM _ont_vectors")
            conn.executemany(
                """INSERT INTO _ont_vectors (object_kind, object_id, model_hash, text_sha256, vector_json)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (
                        kind,
                        oid,
                        model_hash,
                        hashlib.sha256(txt.encode("utf-8")).hexdigest(),
                        json.dumps([round(float(x), 6) for x in mat[idx]]),
                    )
                    for idx, (kind, oid, txt) in enumerate(records)
                ],
            )

    return {
        "ok": True,
        "workspace": workspace,
        "lexical_only": False,
        "indexed": len(records),
        "model_hash": model_hash,
    }


def _lexical_score(query: str, searchable_text: str, exact_keys: list[str]) -> tuple[float, bool]:
    q_stripped = (query or "").strip()
    if not q_stripped:
        return 0.5, False
    q_norm = _norm_ident(q_stripped)
    exact_match = any(q_norm and q_norm == _norm_ident(k) for k in exact_keys if k)

    q_tokens = _tokenize(q_stripped)
    text_low = searchable_text.lower()
    text_tokens = set(_tokenize(searchable_text))

    if not q_tokens:
        return (1.0 if exact_match else 0.0), exact_match

    hits = 0.0
    for qt in q_tokens:
        if qt in text_tokens:
            hits += 1.0
        elif qt in text_low:
            hits += 0.75
    coverage = hits / len(q_tokens)
    if q_stripped.lower() in text_low:
        coverage = min(1.0, coverage + 0.15)
    # Add light character 3-gram similarity over exact keys for typo resilience
    best_tri = max((_trigram_jaccard(q_stripped, k) for k in exact_keys if k), default=0.0)
    combined = max(coverage, best_tri * 0.65)
    if exact_match:
        combined = max(combined, 1.0)
    return min(1.0, combined), exact_match


def _bm25_corpus_scores(
    query: str, docs_tokens: list[list[str]], k1: float = 1.5, b: float = 0.75
) -> list[float]:
    q_tokens = _tokenize(query)
    n_docs = len(docs_tokens)
    if not q_tokens or n_docs == 0:
        return [0.0] * n_docs
    avgdl = sum(len(d) for d in docs_tokens) / n_docs
    if avgdl <= 0.0:
        return [0.0] * n_docs

    df: dict[str, int] = {}
    for qt in set(q_tokens):
        df[qt] = sum(1 for d in docs_tokens if qt in d)

    scores: list[float] = []
    for d in docs_tokens:
        dl = len(d)
        if dl == 0:
            scores.append(0.0)
            continue
        tf_map: dict[str, int] = {}
        for tok in d:
            tf_map[tok] = tf_map.get(tok, 0) + 1
        s = 0.0
        for qt in q_tokens:
            tf = tf_map.get(qt, 0)
            if tf <= 0:
                continue
            idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
            denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
            s += idf * (tf * (k1 + 1.0)) / denom
        scores.append(s)

    max_s = max(scores, default=0.0)
    if max_s <= 0.0:
        return [0.0] * n_docs
    return [s / max_s for s in scores]


def _related_terms_map(
    terms: list[dict[str, Any]], rels: list[dict[str, Any]]
) -> dict[str, list[dict[str, str]]]:
    table_to_terms: dict[str, list[dict[str, Any]]] = {}
    for t in terms:
        for tbl in json.loads(t["tables_json"] or "[]"):
            table_to_terms.setdefault(tbl, []).append(t)

    rel_map: dict[str, dict[str, dict[str, str]]] = {t["id"]: {} for t in terms}
    for r in rels:
        src_terms = table_to_terms.get(r["source_table"], [])
        tgt_terms = table_to_terms.get(r["target_table"], [])
        for st in src_terms:
            for tt in tgt_terms:
                if st["id"] != tt["id"]:
                    rel_map[st["id"]][tt["id"]] = {"id": tt["id"], "name": tt["name"], "status": tt["status"]}
                    rel_map[tt["id"]][st["id"]] = {"id": st["id"], "name": st["name"], "status": st["status"]}
    return {tid: sorted(peers.values(), key=lambda x: x["id"]) for tid, peers in rel_map.items()}


def search_ontology(
    workspace: str,
    query: str,
    kinds: list[str] | None = None,
    certified_only: bool = False,
    limit: int = 10,
    base_dir: str | Path | None = None,
    embedder: Any | None = None,
) -> dict[str, Any]:
    """Search ontology Terms, Attributes, and Metrics with hybrid vector + BM25/trigram scoring."""
    capped_limit = max(1, min(int(limit), 50))
    allowed_kinds = set(kinds) if kinds else {"term", "attribute", "metric"}

    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn:
        catalog = load_catalog(conn)
        terms = [dict(r) for r in conn.execute("SELECT * FROM _ont_terms")]
        attrs = [dict(r) for r in conn.execute("SELECT * FROM _ont_attributes")]
        metrics = [dict(r) for r in conn.execute("SELECT * FROM _ont_metrics")]
        rels = [dict(r) for r in conn.execute("SELECT * FROM _ont_relationships")]
        vec_rows = {
            (r["object_kind"], r["object_id"]): (r["model_hash"], json.loads(r["vector_json"]))
            for r in conn.execute("SELECT * FROM _ont_vectors")
        }

    related_map = _related_terms_map(terms, rels)

    q_vec: array | None = None
    active_hash: str | None = None
    if vec_rows and (query or "").strip():
        active_embedder = embedder if embedder is not None else _try_load_offline_embedder(base_dir=base_dir)
        if active_embedder is not None:
            active_hash = _get_model_hash(active_embedder)
            q_vec = _embed_texts(active_embedder, [query])[0]

    raw_records: list[dict[str, Any]] = []

    if "term" in allowed_kinds:
        for t in terms:
            if certified_only and t["status"] != "certified":
                continue
            t_tables = json.loads(t["tables_json"] or "[]")
            t_syns = json.loads(t["synonyms_json"] or "[]")
            searchable = f"{t['id']} {t['name']} {t['description']} {' '.join(t_syns)} {' '.join(t_tables)}"
            raw_records.append(
                {
                    "kind": "term",
                    "id": t["id"],
                    "name": t["name"],
                    "status": t["status"],
                    "description": t["description"],
                    "tables": t_tables,
                    "column": None,
                    "distinct_ratio": None,
                    "sample_values": [],
                    "related_terms": related_map.get(t["id"], []),
                    "searchable": searchable,
                    "exact_keys": [t["id"], t["name"], *t_syns, *t_tables],
                }
            )

    if "attribute" in allowed_kinds:
        for a in attrs:
            if certified_only and a["status"] != "certified":
                continue
            searchable = f"{a['id']} {a['name']} {a['table_name']} {a['column_name']} {a['role']} {a['description']}"
            col_meta = catalog.get(a["table_name"], {}).get("columns", {}).get(a["column_name"], {})
            raw_records.append(
                {
                    "kind": "attribute",
                    "id": a["id"],
                    "name": a["name"],
                    "term_id": a["term_id"],
                    "role": a["role"],
                    "status": a["status"],
                    "description": a["description"],
                    "tables": [a["table_name"]],
                    "column": a["column_name"],
                    "distinct_ratio": col_meta.get("distinct_ratio"),
                    "sample_values": col_meta.get("sample_values", [])[:5],
                    "related_terms": related_map.get(a["term_id"], []),
                    "searchable": searchable,
                    "exact_keys": [a["id"], a["name"], a["column_name"]],
                }
            )

    if "metric" in allowed_kinds:
        for m in metrics:
            if certified_only and m["status"] != "certified":
                continue
            m_tables = json.loads(m["tables_json"] or "[]")
            searchable = f"{m['id']} {m['name']} {m['description']} {' '.join(m_tables)}"
            raw_records.append(
                {
                    "kind": "metric",
                    "id": m["id"],
                    "name": m["name"],
                    "term_id": m["term_id"],
                    "status": m["status"],
                    "description": m["description"],
                    "tables": m_tables,
                    "column": None,
                    "distinct_ratio": None,
                    "sample_values": [],
                    "related_terms": related_map.get(m["term_id"], []),
                    "searchable": searchable,
                    "exact_keys": [m["id"], m["name"]],
                }
            )

    bm25_scores = _bm25_corpus_scores(query, [_tokenize(r["searchable"]) for r in raw_records])

    candidates: list[dict[str, Any]] = []
    q_stripped = (query or "").strip()
    for rec, bm25_norm in zip(raw_records, bm25_scores):
        cov_lex, exact = _lexical_score(query, rec["searchable"], rec["exact_keys"])
        tri = max((_trigram_jaccard(q_stripped, k) for k in rec["exact_keys"] if k), default=0.0) if q_stripped else 0.0
        lex = min(1.0, 0.55 * cov_lex + 0.30 * bm25_norm + 0.15 * tri) if q_stripped else 0.5
        if exact:
            lex = max(lex, 1.0)

        vec_info = vec_rows.get((rec["kind"], rec["id"]))
        if q_vec is not None and vec_info and vec_info[0] == active_hash:
            cos = max(0.0, _dot_vec(q_vec, vec_info[1]))
            base_score = 0.7 * cos + 0.3 * lex
        else:
            base_score = lex

        if base_score <= 0.0 and not exact and q_stripped:
            continue

        score = base_score + (0.10 if rec["status"] == "certified" else 0.0) + (0.25 if exact else 0.0)
        entry = {k: v for k, v in rec.items() if k not in {"searchable", "exact_keys"}}
        entry["score"] = round(score, 4)
        candidates.append(entry)

    candidates.sort(
        key=lambda item: (
            -item["score"],
            0 if item["status"] == "certified" else 1,
            item["kind"],
            item["id"],
        )
    )
    top_results = candidates[:capped_limit]
    return fit(
        {
            "ok": True,
            "workspace": workspace,
            "query": query,
            "results": top_results,
        },
        list_field="results",
    )


def get_term(
    workspace: str, term_name_or_id: str, base_dir: str | Path | None = None
) -> dict[str, Any]:
    """Fetch complete details for an ontology Term, its attributes, relationships, and metrics."""
    key = (term_name_or_id or "").strip().lower()
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn:
        catalog = load_catalog(conn)
        terms = [dict(r) for r in conn.execute("SELECT * FROM _ont_terms")]
        matched = next(
            (t for t in terms if t["id"].lower() == key or t["name"].lower() == key),
            None,
        )
        if matched is None:
            for t in terms:
                tbls = [x.lower() for x in json.loads(t["tables_json"] or "[]")]
                if key in tbls:
                    matched = t
                    break
        if matched is None:
            return {
                "ok": False,
                "workspace": workspace,
                "error": f"Term {term_name_or_id!r} not found.",
            }

        t_tables = json.loads(matched["tables_json"] or "[]")
        attrs_raw = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM _ont_attributes WHERE term_id = ? ORDER BY table_name, column_name",
                (matched["id"],),
            )
        ]
        attrs: list[dict[str, Any]] = []
        for a in attrs_raw:
            c_meta = catalog.get(a["table_name"], {}).get("columns", {}).get(a["column_name"], {})
            attrs.append(
                {
                    "id": a["id"],
                    "name": a["name"],
                    "table": a["table_name"],
                    "column": a["column_name"],
                    "role": a["role"],
                    "status": a["status"],
                    "description": a["description"],
                    "sqlite_type": c_meta.get("sqlite_type"),
                    "logical_type": c_meta.get("logical_type"),
                    "distinct_ratio": c_meta.get("distinct_ratio"),
                    "is_unique": c_meta.get("is_unique"),
                    "min_value": c_meta.get("min_value"),
                    "max_value": c_meta.get("max_value"),
                    "sample_values": c_meta.get("sample_values", [])[:6],
                }
            )

        rels = [
            dict(r)
            for r in conn.execute("SELECT * FROM _ont_relationships ORDER BY id")
            if r["source_table"] in t_tables or r["target_table"] in t_tables
        ]
        metrics = [
            {
                "id": m["id"],
                "name": m["name"],
                "status": m["status"],
                "description": m["description"],
                "sql": m["sql_text"],
            }
            for m in conn.execute(
                "SELECT * FROM _ont_metrics WHERE term_id = ? ORDER BY id", (matched["id"],)
            )
        ]

    return fit(
        {
            "ok": True,
            "workspace": workspace,
            "term": {
                "id": matched["id"],
                "name": matched["name"],
                "status": matched["status"],
                "description": matched["description"],
                "synonyms": json.loads(matched["synonyms_json"] or "[]"),
                "tables": t_tables,
                "term_family": matched["term_family"],
            },
            "attributes": attrs,
            "relationships": [
                {
                    "id": r["id"],
                    "source_table": r["source_table"],
                    "source_column": r["source_column"],
                    "target_table": r["target_table"],
                    "target_column": r["target_column"],
                    "cardinality": r["cardinality"],
                    "is_default": bool(r["is_default"]),
                    "status": r["status"],
                    "verified_join_ratio": r["verified_join_ratio"],
                    "confidence": r.get("confidence"),
                    "evidence_summary": r.get("evidence_summary") or "",
                    "repair_sql_hint": r.get("repair_sql_hint") or "",
                }
                for r in rels
            ],
            "metrics": metrics,
        },
        list_field="attributes",
    )


def get_metric(
    workspace: str, metric_name_or_id: str, base_dir: str | Path | None = None
) -> dict[str, Any]:
    """Fetch complete definition and lineage for a compiled ontology Metric."""
    key = (metric_name_or_id or "").strip().lower()
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn:
        row = conn.execute(
            "SELECT * FROM _ont_metrics WHERE LOWER(id) = ? OR LOWER(name) = ?", (key, key)
        ).fetchone()
        if row is None:
            return {
                "ok": False,
                "workspace": workspace,
                "error": f"Metric {metric_name_or_id!r} not found.",
            }
        m = dict(row)
        term_row = conn.execute(
            "SELECT id, name, status, tables_json FROM _ont_terms WHERE id = ?", (m["term_id"],)
        ).fetchone()

    return {
        "ok": True,
        "workspace": workspace,
        "metric": {
            "id": m["id"],
            "name": m["name"],
            "term_id": m["term_id"],
            "status": m["status"],
            "description": m["description"],
            "sql": m["sql_text"],
            "normalized_sql": m["normalized_sql"],
            "sql_sha256": m["sql_sha256"],
            "tables": json.loads(m["tables_json"] or "[]"),
            "where_clauses": json.loads(m["where_clauses_json"] or "[]"),
            "lineage": {
                "term_id": term_row["id"] if term_row else m["term_id"],
                "term_name": term_row["name"] if term_row else None,
                "term_status": term_row["status"] if term_row else None,
                "term_tables": json.loads(term_row["tables_json"] or "[]") if term_row else [],
            },
        },
    }


def _resolve_tables(
    identifier: str, terms: list[dict[str, Any]], catalog: dict[str, dict[str, Any]]
) -> list[str]:
    key = (identifier or "").strip().lower()
    for tbl in catalog:
        if tbl.lower() == key:
            return [tbl]
    for t in terms:
        if t["id"].lower() == key or t["name"].lower() == key:
            return list(json.loads(t["tables_json"] or "[]"))
        syns = [s.lower() for s in json.loads(t["synonyms_json"] or "[]")]
        if key in syns:
            return list(json.loads(t["tables_json"] or "[]"))
    return []


def _dijkstra_shortest_path(
    adj: dict[str, dict[str, tuple[float, dict[str, Any]]]],
    start: str,
    goal: str,
) -> tuple[float, list[str]] | None:
    if start == goal:
        return 0.0, [start]
    heap: list[tuple[float, int, list[str]]] = [(0.0, 1, [start])]
    best: dict[str, tuple[float, int]] = {start: (0.0, 1)}

    while heap:
        cost, hops, path = heapq.heappop(heap)
        node = path[-1]
        if (cost, hops) > best.get(node, (float("inf"), 10**9)):
            continue
        if node == goal:
            return cost, path
        for nbr, (w, _rel) in sorted(adj.get(node, {}).items()):
            ncost = round(cost + w, 8)
            nhops = hops + 1
            if (ncost, nhops) < best.get(nbr, (float("inf"), 10**9)):
                best[nbr] = (ncost, nhops)
                heapq.heappush(heap, (ncost, nhops, [*path, nbr]))
    return None


def find_join_path(
    workspace: str, source: str, target: str, base_dir: str | Path | None = None
) -> dict[str, Any]:
    """Find the lowest-cost join path between two Terms or physical tables using stdlib Dijkstra."""
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn:
        catalog = load_catalog(conn)
        terms = [dict(r) for r in conn.execute("SELECT * FROM _ont_terms")]
        rels = [dict(r) for r in conn.execute("SELECT * FROM _ont_relationships")]

    src_tables = _resolve_tables(source, terms, catalog)
    tgt_tables = _resolve_tables(target, terms, catalog)
    if not src_tables:
        return {"ok": False, "workspace": workspace, "error": f"Unknown source term/table: {source!r}"}
    if not tgt_tables:
        return {"ok": False, "workspace": workspace, "error": f"Unknown target term/table: {target!r}"}

    adj: dict[str, dict[str, tuple[float, dict[str, Any]]]] = {tbl: {} for tbl in catalog}
    for rel in rels:
        u = rel["source_table"]
        v = rel["target_table"]
        if u not in adj or v not in adj:
            continue
        is_def = bool(rel["is_default"])
        is_cert = rel["status"] == "certified"
        weight = (1.0 if is_cert else 1.2) if is_def else (2.0 if is_cert else 2.2)
        if v not in adj[u] or weight < adj[u][v][0]:
            adj[u][v] = (weight, rel)
            adj[v][u] = (weight, rel)

    best_path: list[str] | None = None
    best_rank: tuple[float, int, list[str]] | None = None
    for s in src_tables:
        for t in tgt_tables:
            found = _dijkstra_shortest_path(adj, s, t)
            if found is None:
                continue
            cost, path = found
            cand_rank = (round(cost, 8), len(path), path)
            if best_rank is None or cand_rank < best_rank:
                best_rank = cand_rank
                best_path = path

    if best_path is None:
        return {
            "ok": False,
            "workspace": workspace,
            "source": source,
            "target": target,
            "error": f"No verified join path exists between {src_tables} and {tgt_tables}.",
        }

    steps: list[dict[str, Any]] = []
    sql_joins: list[str] = []
    draft_warnings: list[str] = []
    fanout_risk = False

    for i in range(len(best_path) - 1):
        u = best_path[i]
        v = best_path[i + 1]
        _w, rel = adj[u][v]
        if u == rel["source_table"] and v == rel["target_table"]:
            u_col, v_col = rel["source_column"], rel["target_column"]
            direction = rel["cardinality"]
        else:
            u_col, v_col = rel["target_column"], rel["source_column"]
            direction = "one_to_many" if rel["cardinality"] == "many_to_one" else rel["cardinality"]

        v_col_meta = catalog.get(v, {}).get("columns", {}).get(v_col, {})
        if direction == "one_to_many" or not v_col_meta.get("is_unique", False):
            fanout_risk = True

        if rel["status"] == "draft":
            draft_warnings.append(
                f"Relationship {rel['id']} ({u}.{u_col} -> {v}.{v_col}) is status='draft'."
            )

        join_clause = f"JOIN {quote_ident(v)} ON {quote_ident(u)}.{quote_ident(u_col)} = {quote_ident(v)}.{quote_ident(v_col)}"
        sql_joins.append(join_clause)
        steps.append(
            {
                "relationship_id": rel["id"],
                "from_table": u,
                "from_column": u_col,
                "to_table": v,
                "to_column": v_col,
                "traversal_cardinality": direction,
                "status": rel["status"],
                "is_default": bool(rel["is_default"]),
                "verified_join_ratio": rel["verified_join_ratio"],
                "confidence": rel.get("confidence"),
                "evidence_summary": rel.get("evidence_summary") or "",
                "repair_sql_hint": rel.get("repair_sql_hint") or "",
                "sql_join": join_clause,
            }
        )

    return {
        "ok": True,
        "workspace": workspace,
        "source": best_path[0],
        "target": best_path[-1],
        "tables": best_path,
        "hops": len(steps),
        "steps": steps,
        "sql_joins": sql_joins,
        "fanout_risk": fanout_risk,
        "draft_warnings": draft_warnings,
    }


def check_answerable(
    workspace: str, concepts: list[str], base_dir: str | Path | None = None
) -> dict[str, Any]:
    """Check whether required domain concepts are covered by compiled Terms, Attributes, or Metrics."""
    cleaned_concepts = [str(c).strip() for c in concepts if str(c).strip()]
    if not cleaned_concepts:
        return {
            "ok": True,
            "workspace": workspace,
            "coverage_ratio": 1.0,
            "covered": [],
            "uncovered": [],
        }

    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn:
        terms = [dict(r) for r in conn.execute("SELECT * FROM _ont_terms")]
        attrs = [dict(r) for r in conn.execute("SELECT * FROM _ont_attributes")]
        metrics = [dict(r) for r in conn.execute("SELECT * FROM _ont_metrics")]

    items: list[tuple[str, str, str, str, str, list[str]]] = []
    for t in terms:
        syns = json.loads(t["synonyms_json"] or "[]")
        tbls = json.loads(t["tables_json"] or "[]")
        txt = f"{t['id']} {t['name']} {t['description']} {' '.join(syns)} {' '.join(tbls)}"
        items.append(("term", t["id"], t["name"], t["status"], txt, [t["id"], t["name"], *syns, *tbls]))
    for a in attrs:
        txt = f"{a['id']} {a['name']} {a['table_name']} {a['column_name']} {a['description']}"
        items.append(("attribute", a["id"], a["name"], a["status"], txt, [a["id"], a["name"], a["column_name"]]))
    for m in metrics:
        txt = f"{m['id']} {m['name']} {m['description']}"
        items.append(("metric", m["id"], m["name"], m["status"], txt, [m["id"], m["name"]]))

    covered: list[dict[str, Any]] = []
    uncovered: list[dict[str, Any]] = []

    for concept in cleaned_concepts:
        best_item: dict[str, Any] | None = None
        best_score = 0.0
        for kind, oid, name, status, txt, keys in items:
            raw_score, exact = _lexical_score(concept, txt, keys)
            if exact:
                raw_score = 1.0
            if raw_score > best_score or (
                raw_score == best_score and best_item is not None and status == "certified" and best_item["status"] != "certified"
            ):
                best_score = raw_score
                best_item = {
                    "concept": concept,
                    "match_kind": kind,
                    "match_id": oid,
                    "match_name": name,
                    "status": status,
                    "score": round(raw_score, 4),
                }

        if best_item is not None and best_score >= 0.35:
            covered.append(best_item)
        else:
            uncovered.append(
                {
                    "concept": concept,
                    "best_score": round(best_score, 4),
                }
            )

    coverage_ratio = round(len(covered) / len(cleaned_concepts), 4)
    return {
        "ok": True,
        "workspace": workspace,
        "coverage_ratio": coverage_ratio,
        "covered": covered,
        "uncovered": uncovered,
    }
