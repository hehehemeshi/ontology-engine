"""Command-line interface for ontology-engine."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .budget import fit
from .compiler import compile_ontology, export_ossie, scaffold_ontology
from .diagnostics import explain_relationships, export_xai_html
from .guardrails import run_sql, validate_sql
from .ingest import ingest_source
from .mcp_server import make_server
from .priors import ingest_priors
from .profiler import profile_workspace
from .search import (
    build_vectors,
    check_answerable,
    find_join_path,
    get_metric,
    get_term,
    search_ontology,
)
from .store import list_workspace_summaries


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ontology-engine",
        description="Zero-LLM deterministic ontology compiler and guardrailed SQL MCP server.",
    )
    parser.add_argument(
        "--local-dir",
        default=None,
        help="Override confined .local storage directory (defaults to <repo>/.local).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ing = sub.add_parser("ingest", help="Ingest a read-only file or directory into a workspace.")
    p_ing.add_argument("workspace")
    p_ing.add_argument("source_path")
    p_ing.add_argument("--force", action="store_true")

    p_pri = sub.add_parser("ingest-priors", help="Ingest static SQL DDL/Views/Procs and CSV/XLSX/JSON dictionaries as FK priors.")
    p_pri.add_argument("workspace")
    p_pri.add_argument("prior_path")

    p_prof = sub.add_parser("profile", help="Profile tables/columns and discover FK candidates.")
    p_prof.add_argument("workspace")

    p_xai = sub.add_parser("explain", help="Explain FK decisions, repair SQL hints, or export standalone xAI HTML.")
    p_xai.add_argument("workspace")
    p_xai.add_argument("--table", dest="table_or_term", default=None, help="Filter by table or term name.")
    p_xai.add_argument("--decision", default=None, choices=["selected", "needs_repair", "rejected"])
    p_xai.add_argument("--html", dest="html_path", default=None, help="Write standalone design-system xAI HTML report.")

    p_scaf = sub.add_parser("scaffold", help="Generate or non-destructively merge draft ontology.yaml.")
    p_scaf.add_argument("workspace")
    p_scaf.add_argument("yaml_path")

    p_comp = sub.add_parser("compile", help="Validate and atomically compile ontology.yaml into SQLite.")
    p_comp.add_argument("workspace")
    p_comp.add_argument("yaml_path")

    p_emb = sub.add_parser("embed", help="Build offline vectors (or report lexical-only fallback).")
    p_emb.add_argument("workspace")

    sub.add_parser("workspaces", help="List available workspaces and summary counts.")

    p_srch = sub.add_parser("search", help="Search ontology Terms, Attributes, and Metrics.")
    p_srch.add_argument("workspace")
    p_srch.add_argument("query")
    p_srch.add_argument("--kinds", default=None, help="Comma-separated kinds: term,attribute,metric")
    p_srch.add_argument("--certified-only", action="store_true")
    p_srch.add_argument("--limit", type=int, default=10)

    p_term = sub.add_parser("term", help="Get full Term details, attributes, relationships, and metrics.")
    p_term.add_argument("workspace")
    p_term.add_argument("term_name_or_id")

    p_jp = sub.add_parser("join-path", help="Find preferred join path between two Terms or tables.")
    p_jp.add_argument("workspace")
    p_jp.add_argument("source")
    p_jp.add_argument("target")

    p_met = sub.add_parser("metric", help="Get compiled Metric definition and lineage.")
    p_met.add_argument("workspace")
    p_met.add_argument("metric_name_or_id")

    p_chk = sub.add_parser("check-answerable", help="Check domain concept coverage.")
    p_chk.add_argument("workspace")
    p_chk.add_argument("concepts", nargs="+")

    p_val = sub.add_parser("validate-sql", help="Validate a read-only SELECT query.")
    p_val.add_argument("workspace")
    p_val.add_argument("sql")
    p_val.add_argument("--retrieved-tables", default=None, help="Comma-separated retrieved tables (optional).")
    p_val.add_argument("--retrieved-metrics", default=None, help="Comma-separated retrieved metric IDs (optional).")

    p_sql = sub.add_parser("sql", help="Run a guardrailed read-only SELECT query.")
    p_sql.add_argument("workspace")
    p_sql.add_argument("sql")
    p_sql.add_argument("--allow-warnings", action="store_true")
    p_sql.add_argument("--limit", type=int, default=100)
    p_sql.add_argument("--retrieved-tables", default=None, help="Comma-separated retrieved tables (optional).")
    p_sql.add_argument("--retrieved-metrics", default=None, help="Comma-separated retrieved metric IDs (optional).")

    p_exp = sub.add_parser("export-ossie", help="Export compiled ontology to OSSIE 3-file YAML bundle.")
    p_exp.add_argument("workspace")
    p_exp.add_argument("out_dir")

    sub.add_parser("serve-mcp", help="Run the FastMCP stdio server.")
    return parser


def _parse_csv_arg(val: str | None) -> list[str] | None:
    if val is None:
        return None
    return [x.strip() for x in val.split(",") if x.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    base_dir = Path(args.local_dir) if args.local_dir else None

    try:
        cmd = args.command
        if cmd == "serve-mcp":
            server = make_server(base_dir=base_dir)
            server.run()
            return 0

        res: dict[str, Any]
        if cmd == "ingest":
            res = ingest_source(args.workspace, args.source_path, base_dir=base_dir, force=args.force)
        elif cmd == "ingest-priors":
            res = ingest_priors(args.workspace, args.prior_path, base_dir=base_dir)
        elif cmd == "profile":
            res = profile_workspace(args.workspace, base_dir=base_dir)
        elif cmd == "explain":
            if args.html_path:
                res = export_xai_html(args.workspace, args.html_path, base_dir=base_dir)
            else:
                res = explain_relationships(
                    args.workspace,
                    table_or_term=args.table_or_term,
                    decision=args.decision,
                    base_dir=base_dir,
                )
        elif cmd == "scaffold":
            res = scaffold_ontology(args.workspace, args.yaml_path, base_dir=base_dir)
        elif cmd == "compile":
            res = compile_ontology(args.workspace, args.yaml_path, base_dir=base_dir)
        elif cmd == "embed":
            res = build_vectors(args.workspace, base_dir=base_dir)
        elif cmd == "workspaces":
            res = fit({"ok": True, "workspaces": list_workspace_summaries(base_dir=base_dir)}, list_field="workspaces")
        elif cmd == "search":
            res = search_ontology(
                args.workspace,
                args.query,
                kinds=_parse_csv_arg(args.kinds),
                certified_only=args.certified_only,
                limit=args.limit,
                base_dir=base_dir,
            )
        elif cmd == "term":
            res = get_term(args.workspace, args.term_name_or_id, base_dir=base_dir)
        elif cmd == "join-path":
            res = find_join_path(args.workspace, args.source, args.target, base_dir=base_dir)
        elif cmd == "metric":
            res = get_metric(args.workspace, args.metric_name_or_id, base_dir=base_dir)
        elif cmd == "check-answerable":
            res = check_answerable(args.workspace, args.concepts, base_dir=base_dir)
        elif cmd == "validate-sql":
            res = validate_sql(
                args.workspace,
                args.sql,
                retrieved_tables=_parse_csv_arg(args.retrieved_tables),
                retrieved_metrics=_parse_csv_arg(args.retrieved_metrics),
                base_dir=base_dir,
            )
        elif cmd == "sql":
            res = run_sql(
                args.workspace,
                args.sql,
                allow_warnings=args.allow_warnings,
                limit=args.limit,
                retrieved_tables=_parse_csv_arg(args.retrieved_tables),
                retrieved_metrics=_parse_csv_arg(args.retrieved_metrics),
                base_dir=base_dir,
            )
        elif cmd == "export-ossie":
            res = export_ossie(args.workspace, args.out_dir, base_dir=base_dir)
        else:
            parser.error(f"Unknown command: {cmd}")
            return 2

        print(json.dumps(res, indent=2, ensure_ascii=False, default=str))
        return 0 if res.get("ok", True) else 1
    except Exception as exc:
        print(
            json.dumps({"ok": False, "error": str(exc)}, indent=2, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
