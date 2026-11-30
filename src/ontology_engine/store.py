"""Confined SQLite workspace store and C-level SQL authorizer/inspector."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import quote

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCAL_DIR = PROJECT_ROOT / ".local"
WORKSPACE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS _meta_sources (
    sha256 TEXT PRIMARY KEY,
    source_path TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    tables_json TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS _catalog_tables (
    table_name TEXT PRIMARY KEY,
    original_name TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    term_family TEXT,
    profiled_at TEXT
);

CREATE TABLE IF NOT EXISTS _catalog_columns (
    table_name TEXT NOT NULL,
    column_name TEXT NOT NULL,
    original_name TEXT NOT NULL,
    ordinal_position INTEGER NOT NULL,
    sqlite_type TEXT NOT NULL,
    logical_type TEXT NOT NULL,
    non_null_count INTEGER NOT NULL DEFAULT 0,
    null_count INTEGER NOT NULL DEFAULT 0,
    distinct_count INTEGER NOT NULL DEFAULT 0,
    distinct_ratio REAL,
    is_unique INTEGER NOT NULL DEFAULT 0,
    is_key_candidate INTEGER NOT NULL DEFAULT 0,
    min_value TEXT,
    max_value TEXT,
    date_format TEXT,
    sample_values_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (table_name, column_name)
);

CREATE TABLE IF NOT EXISTS _catalog_fk_candidates (
    source_table TEXT NOT NULL,
    source_column TEXT NOT NULL,
    target_table TEXT NOT NULL,
    target_column TEXT NOT NULL,
    containment REAL NOT NULL,
    join_match_count INTEGER NOT NULL,
    join_match_ratio REAL NOT NULL,
    cardinality TEXT NOT NULL,
    PRIMARY KEY (source_table, source_column, target_table, target_column)
);

CREATE TABLE IF NOT EXISTS _ont_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS _ont_terms (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    description TEXT NOT NULL,
    synonyms_json TEXT NOT NULL DEFAULT '[]',
    tables_json TEXT NOT NULL DEFAULT '[]',
    term_family TEXT
);

CREATE TABLE IF NOT EXISTS _ont_attributes (
    id TEXT PRIMARY KEY,
    term_id TEXT NOT NULL,
    name TEXT NOT NULL,
    table_name TEXT NOT NULL,
    column_name TEXT NOT NULL,
    role TEXT NOT NULL,
    status TEXT NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS _ont_relationships (
    id TEXT PRIMARY KEY,
    source_table TEXT NOT NULL,
    source_column TEXT NOT NULL,
    target_table TEXT NOT NULL,
    target_column TEXT NOT NULL,
    cardinality TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    verified_join_ratio REAL,
    description TEXT NOT NULL DEFAULT '',
    confidence REAL,
    evidence_summary TEXT NOT NULL DEFAULT '',
    repair_sql_hint TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS _prior_tables (
    table_name TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT '',
    grain_hint TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS _prior_columns (
    table_name TEXT NOT NULL,
    column_name TEXT NOT NULL,
    role_hint TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    enum_hint TEXT NOT NULL DEFAULT '',
    is_pk_hint INTEGER NOT NULL DEFAULT 0,
    source_file TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (table_name, column_name)
);

CREATE TABLE IF NOT EXISTS _prior_relationships (
    source_table TEXT NOT NULL,
    source_column TEXT NOT NULL,
    target_table TEXT NOT NULL,
    target_column TEXT NOT NULL,
    prior_kind TEXT NOT NULL,
    frequency INTEGER NOT NULL DEFAULT 1,
    constraint_name TEXT NOT NULL DEFAULT '',
    extra_join_pairs_json TEXT NOT NULL DEFAULT '[]',
    source_file TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_table, source_column, target_table, target_column, prior_kind)
);

CREATE TABLE IF NOT EXISTS _catalog_fk_decisions (
    source_table TEXT NOT NULL,
    source_column TEXT NOT NULL,
    target_table TEXT NOT NULL,
    target_column TEXT NOT NULL,
    decision TEXT NOT NULL,
    confidence REAL NOT NULL,
    containment REAL,
    join_match_count INTEGER,
    join_match_ratio REAL,
    cardinality TEXT,
    prior_kinds_json TEXT NOT NULL DEFAULT '[]',
    prior_frequency INTEGER NOT NULL DEFAULT 0,
    evidence_summary TEXT NOT NULL,
    rejection_or_issue_code TEXT,
    repair_strategy TEXT,
    repair_sql_hint TEXT,
    repaired_containment REAL,
    repaired_join_ratio REAL,
    sample_matches_json TEXT NOT NULL DEFAULT '[]',
    sample_orphans_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (source_table, source_column, target_table, target_column)
);

CREATE TABLE IF NOT EXISTS _ont_metrics (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    term_id TEXT NOT NULL,
    status TEXT NOT NULL,
    description TEXT NOT NULL,
    sql_text TEXT NOT NULL,
    normalized_sql TEXT NOT NULL,
    sql_sha256 TEXT NOT NULL,
    tables_json TEXT NOT NULL DEFAULT '[]',
    where_clauses_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS _ont_vectors (
    object_kind TEXT NOT NULL,
    object_id TEXT NOT NULL,
    model_hash TEXT NOT NULL,
    text_sha256 TEXT NOT NULL,
    vector_json TEXT NOT NULL,
    PRIMARY KEY (object_kind, object_id)
);
"""

ALLOWED_SQLITE_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        getattr(sqlite3, "SQLITE_RECURSIVE", 33),
    }
)


class SecurityBoundaryError(ValueError):
    """Raised when a path or SQL operation violates confinement or read-only rules."""


def assert_safe_path(path: str | Path) -> Path:
    """Reject path traversal (`..`) and symlink/junction redirection across ancestors."""
    raw = Path(path)
    if ".." in raw.parts:
        raise SecurityBoundaryError(f"Path traversal ('..') is disallowed: {path}")
    abs_p = raw.absolute()
    for anc in [abs_p, *abs_p.parents]:
        if anc.exists() and anc.resolve() != anc:
            raise SecurityBoundaryError(f"Symlink/junction path redirection is disallowed: {anc}")
    return abs_p


def resolve_local_dir(base_dir: str | Path | None = None) -> Path:
    """Resolve and validate the confined `.local` directory."""
    env_override = os.environ.get("ONTOLOGY_ENGINE_LOCAL_DIR", "").strip()
    target = Path(base_dir) if base_dir is not None else (
        Path(env_override) if env_override else DEFAULT_LOCAL_DIR
    )
    abs_target = target.absolute()
    if target.exists() and target.resolve() != abs_target:
        raise SecurityBoundaryError(f"Local directory must not redirect via link: {target}")
    abs_target.mkdir(parents=True, exist_ok=True)
    if abs_target.resolve() != abs_target:
        raise SecurityBoundaryError(f"Resolved local directory escaped boundary: {abs_target}")
    return abs_target


def validate_workspace_slug(workspace: str) -> str:
    slug = (workspace or "").strip()
    if not WORKSPACE_SLUG_RE.fullmatch(slug):
        raise ValueError(
            f"Invalid workspace slug {workspace!r}; expected lowercase [a-z0-9_-] (1..64 chars)."
        )
    return slug


def workspace_dir(workspace: str, base_dir: str | Path | None = None, create: bool = True) -> Path:
    slug = validate_workspace_slug(workspace)
    root = resolve_local_dir(base_dir) / "workspaces" / slug
    if root.exists() and root.resolve() != root.absolute():
        raise SecurityBoundaryError(f"Workspace directory redirects through a link: {root}")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def workspace_db_path(
    workspace: str, base_dir: str | Path | None = None, must_exist: bool = False
) -> Path:
    wdir = workspace_dir(workspace, base_dir=base_dir, create=not must_exist)
    db_path = wdir / "store.sqlite3"
    if must_exist and not db_path.is_file():
        raise FileNotFoundError(f"Workspace {workspace!r} does not exist at {db_path}")
    if db_path.exists() and db_path.resolve() != db_path.absolute():
        raise SecurityBoundaryError(f"Workspace DB redirects through a link: {db_path}")
    return db_path


def list_workspace_summaries(base_dir: str | Path | None = None) -> list[dict[str, Any]]:
    root = resolve_local_dir(base_dir) / "workspaces"
    if not root.is_dir():
        return []
    summaries: list[dict[str, Any]] = []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or not WORKSPACE_SLUG_RE.fullmatch(folder.name):
            continue
        db_path = folder / "store.sqlite3"
        if not db_path.is_file():
            continue
        with closing(connect_readonly(db_path, allow_internal_tables=True)) as conn:
            tables = conn.execute("SELECT COUNT(*) FROM _catalog_tables").fetchone()[0]
            terms = conn.execute("SELECT COUNT(*) FROM _ont_terms").fetchone()[0]
            certified_terms = conn.execute(
                "SELECT COUNT(*) FROM _ont_terms WHERE status = 'certified'"
            ).fetchone()[0]
            rels = conn.execute("SELECT COUNT(*) FROM _ont_relationships").fetchone()[0]
            metrics = conn.execute("SELECT COUNT(*) FROM _ont_metrics").fetchone()[0]
            vectors = conn.execute("SELECT COUNT(*) FROM _ont_vectors").fetchone()[0]
            compiled_row = conn.execute(
                "SELECT value FROM _ont_meta WHERE key = 'compiled_at'"
            ).fetchone()
            try:
                prior_rels = conn.execute("SELECT COUNT(*) FROM _prior_relationships").fetchone()[0]
            except sqlite3.OperationalError:
                prior_rels = 0
            try:
                needs_repair = conn.execute(
                    "SELECT COUNT(*) FROM _catalog_fk_decisions WHERE decision = 'needs_repair'"
                ).fetchone()[0]
            except sqlite3.OperationalError:
                needs_repair = 0
        summaries.append(
            {
                "workspace": folder.name,
                "tables": tables,
                "terms": terms,
                "certified_terms": certified_terms,
                "relationships": rels,
                "metrics": metrics,
                "indexed_vectors": vectors,
                "prior_relationships": prior_rels,
                "needs_repair_fks": needs_repair,
                "compiled_at": compiled_row[0] if compiled_row else None,
                "ready_for_queries": tables > 0 and terms > 0,
            }
        )
    return summaries


def _ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    """Apply safe additive column migrations for pre-v0.3 workspaces."""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(_ont_relationships)")}
    migrations = [
        ("confidence", "REAL"),
        ("evidence_summary", "TEXT NOT NULL DEFAULT ''"),
        ("repair_sql_hint", "TEXT NOT NULL DEFAULT ''"),
    ]
    for col_name, col_ddl in migrations:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE _ont_relationships ADD COLUMN {col_name} {col_ddl}")


def connect_rw(workspace: str, base_dir: str | Path | None = None) -> sqlite3.Connection:
    db_path = workspace_db_path(workspace, base_dir=base_dir, must_exist=False)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    _ensure_schema_migrations(conn)
    return conn


def _sqlite_ro_uri(db_path: Path) -> str:
    posix = db_path.resolve().as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    return f"file:{quote(posix, safe='/:')}?mode=ro"


def _make_readonly_authorizer(
    allow_internal_tables: bool = False,
    reads_sink: set[tuple[str, str]] | None = None,
    functions_sink: set[str] | None = None,
    denied_reasons: list[str] | None = None,
):
    def authorizer(
        action: int,
        arg1: str | None,
        arg2: str | None,
        db_name: str | None,
        trigger_name: str | None,
    ) -> int:
        if action not in ALLOWED_SQLITE_ACTIONS:
            if denied_reasons is not None:
                denied_reasons.append(f"Disallowed SQLite action code {action} ({arg1 or ''})")
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_READ:
            tbl = arg1 or ""
            col = arg2 or ""
            if tbl.lower().startswith("sqlite_"):
                if denied_reasons is not None:
                    denied_reasons.append(f"Access to system schema table {tbl!r} is denied.")
                return sqlite3.SQLITE_DENY
            if not allow_internal_tables and tbl.startswith("_"):
                if denied_reasons is not None:
                    denied_reasons.append(f"Access to internal metadata table {tbl!r} is denied.")
                return sqlite3.SQLITE_DENY
            if reads_sink is not None and tbl and not tbl.startswith("_"):
                reads_sink.add((tbl, col))
        elif action == sqlite3.SQLITE_FUNCTION and arg1 and functions_sink is not None:
            functions_sink.add(arg1.upper())
        return sqlite3.SQLITE_OK

    return authorizer


def connect_readonly(
    db_or_workspace: str | Path,
    base_dir: str | Path | None = None,
    allow_internal_tables: bool = False,
) -> sqlite3.Connection:
    if isinstance(db_or_workspace, Path) or str(db_or_workspace).endswith(".sqlite3"):
        db_path = Path(db_or_workspace)
        if not db_path.is_file():
            raise FileNotFoundError(f"Database file not found: {db_path}")
    else:
        db_path = workspace_db_path(str(db_or_workspace), base_dir=base_dir, must_exist=True)
    conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    conn.set_authorizer(_make_readonly_authorizer(allow_internal_tables=allow_internal_tables))
    return conn


def quote_ident(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


def strip_sql_comments_and_literals(sql: str) -> str:
    """Replace SQL comments and quoted literals with placeholders for structural checks."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
        elif ch in ("'", '"'):
            quote_char = ch
            i += 1
            while i < n:
                if sql[i] == quote_char:
                    if i + 1 < n and sql[i + 1] == quote_char:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append("''" if quote_char == "'" else '"id"')
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def ensure_single_select(sql: str) -> str:
    """Verify *sql* is a single non-empty SELECT or WITH statement and strip trailing `;`."""
    cleaned = (sql or "").strip()
    if not cleaned:
        raise ValueError("SQL query must not be empty.")
    while cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    if not cleaned:
        raise ValueError("SQL query must not be empty.")
    skeleton = strip_sql_comments_and_literals(cleaned).strip()
    if ";" in skeleton:
        raise SecurityBoundaryError("Multiple SQL statements are denied; submit one SELECT query.")
    first_token = skeleton.split(None, 1)[0].upper() if skeleton else ""
    if first_token not in ("SELECT", "WITH"):
        raise SecurityBoundaryError(
            f"Only read-only SELECT / WITH queries are permitted (got {first_token!r})."
        )
    return cleaned


@dataclass
class SqlInspection:
    ok: bool
    cleaned_sql: str = ""
    error: str | None = None
    denied_reasons: list[str] = field(default_factory=list)
    tables: set[str] = field(default_factory=set)
    columns_by_table: dict[str, set[str]] = field(default_factory=dict)
    functions: set[str] = field(default_factory=set)
    query_plan: list[str] = field(default_factory=list)


def inspect_sql(conn: sqlite3.Connection, sql: str) -> SqlInspection:
    """Compile *sql* via EXPLAIN + EXPLAIN QUERY PLAN under a strict read-only authorizer."""
    try:
        cleaned = ensure_single_select(sql)
    except ValueError as exc:
        return SqlInspection(ok=False, error=str(exc))

    reads: set[tuple[str, str]] = set()
    functions: set[str] = set()
    denied: list[str] = []

    conn.set_authorizer(
        _make_readonly_authorizer(
            allow_internal_tables=False,
            reads_sink=reads,
            functions_sink=functions,
            denied_reasons=denied,
        )
    )
    try:
        conn.execute(f"EXPLAIN {cleaned}").fetchall()
        plan_rows = conn.execute(f"EXPLAIN QUERY PLAN {cleaned}").fetchall()
        plan = [str(row["detail"]) for row in plan_rows if "detail" in row.keys()]
    except sqlite3.Error as exc:
        msg = "; ".join(denied) if denied else str(exc)
        return SqlInspection(
            ok=False,
            cleaned_sql=cleaned,
            error=msg,
            denied_reasons=denied,
        )
    finally:
        conn.set_authorizer(_make_readonly_authorizer(allow_internal_tables=True))

    tables: set[str] = set()
    cols_by_table: dict[str, set[str]] = {}
    for tbl, col in reads:
        tables.add(tbl)
        cols_by_table.setdefault(tbl, set())
        if col:
            cols_by_table[tbl].add(col)

    return SqlInspection(
        ok=True,
        cleaned_sql=cleaned,
        tables=tables,
        columns_by_table=cols_by_table,
        functions=functions,
        query_plan=plan,
    )


def load_catalog(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Return catalog metadata keyed by physical table_name."""
    tables: dict[str, dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM _catalog_tables ORDER BY table_name"):
        t_dict = dict(row)
        t_dict["columns"] = {}
        tables[t_dict["table_name"]] = t_dict
    for row in conn.execute(
        "SELECT * FROM _catalog_columns ORDER BY table_name, ordinal_position"
    ):
        c_dict = dict(row)
        c_dict["sample_values"] = json.loads(c_dict.pop("sample_values_json") or "[]")
        c_dict["is_unique"] = bool(c_dict["is_unique"])
        c_dict["is_key_candidate"] = bool(c_dict["is_key_candidate"])
        tbl = c_dict["table_name"]
        if tbl in tables:
            tables[tbl]["columns"][c_dict["column_name"]] = c_dict
    return tables
