"""Curated 9-tool pure-stdlib stdio MCP server with session retrieval-scope tracking."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .budget import fit
from .diagnostics import explain_relationships as diag_explain_relationships
from .guardrails import run_sql as guardrail_run_sql
from .guardrails import validate_sql as guardrail_validate_sql
from .mcp_stdio import StdioMCPServer, ToolAnnotations
from .search import check_answerable as search_check_answerable
from .search import find_join_path as search_find_join_path
from .search import get_metric as search_get_metric
from .search import get_term as search_get_term
from .search import search_ontology as search_ont
from .store import list_workspace_summaries

READONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def make_server(base_dir: str | Path | None = None) -> StdioMCPServer:
    """Create a pure-stdlib MCP server exposing the 9 curated read-only ontology & SQL tools."""
    mcp = StdioMCPServer(
        name="ontology-engine",
        instructions=(
            "Read-only ontology explorer and guardrailed SQL analytics server. "
            "Always inspect workspaces and retrieve ontology terms/tables/metrics/join paths "
            "before calling validate_sql or run_sql. Disclose any draft dependencies."
        ),
    )

    retrieved_tables_by_workspace: dict[str, set[str]] = {}
    retrieved_metrics_by_workspace: dict[str, set[str]] = {}

    def _tbl_set(workspace: str) -> set[str]:
        return retrieved_tables_by_workspace.setdefault(workspace, set())

    def _met_set(workspace: str) -> set[str]:
        return retrieved_metrics_by_workspace.setdefault(workspace, set())

    @mcp.tool(
        name="list_workspaces",
        description="List all ingested ontology workspaces and their readiness/counts.",
        annotations=READONLY_ANNOTATIONS,
    )
    def list_workspaces() -> dict[str, Any]:
        summaries = list_workspace_summaries(base_dir=base_dir)
        return fit({"ok": True, "workspaces": summaries}, list_field="workspaces")

    @mcp.tool(
        name="check_answerable",
        description="Check whether a list of domain concepts is covered by compiled Terms, Attributes, or Metrics.",
        annotations=READONLY_ANNOTATIONS,
    )
    def check_answerable(workspace: str, concepts: list[str]) -> dict[str, Any]:
        return search_check_answerable(workspace, concepts, base_dir=base_dir)

    @mcp.tool(
        name="search_ontology",
        description="Hybrid lexical/offline-vector search over ontology Terms, Attributes, and Metrics.",
        annotations=READONLY_ANNOTATIONS,
    )
    def search_ontology(
        workspace: str,
        query: str,
        kinds: list[str] | None = None,
        certified_only: bool = False,
        limit: int = 10,
    ) -> dict[str, Any]:
        res = search_ont(
            workspace,
            query,
            kinds=kinds,
            certified_only=certified_only,
            limit=limit,
            base_dir=base_dir,
        )
        if res.get("ok"):
            tbls = _tbl_set(workspace)
            mets = _met_set(workspace)
            for item in res.get("results", []):
                for t in item.get("tables") or []:
                    tbls.add(t)
                if item.get("kind") == "metric" and item.get("id"):
                    mets.add(item["id"])
        return res

    @mcp.tool(
        name="get_term",
        description="Inspect a Term's physical tables, column attributes/stats, relationships, and metrics.",
        annotations=READONLY_ANNOTATIONS,
    )
    def get_term(workspace: str, term: str) -> dict[str, Any]:
        res = search_get_term(workspace, term, base_dir=base_dir)
        if res.get("ok"):
            tbls = _tbl_set(workspace)
            mets = _met_set(workspace)
            for t in res.get("term", {}).get("tables") or []:
                tbls.add(t)
            for m in res.get("metrics") or []:
                if m.get("id"):
                    mets.add(m["id"])
        return res

    @mcp.tool(
        name="find_join_path",
        description="Find the preferred verified join path between two Terms or tables.",
        annotations=READONLY_ANNOTATIONS,
    )
    def find_join_path(workspace: str, source: str, target: str) -> dict[str, Any]:
        res = search_find_join_path(workspace, source, target, base_dir=base_dir)
        if res.get("ok"):
            tbls = _tbl_set(workspace)
            for t in res.get("tables") or []:
                tbls.add(t)
        return res

    @mcp.tool(
        name="get_metric",
        description="Fetch a compiled Metric's exact SQL, status, tables, and lineage.",
        annotations=READONLY_ANNOTATIONS,
    )
    def get_metric(workspace: str, metric: str) -> dict[str, Any]:
        res = search_get_metric(workspace, metric, base_dir=base_dir)
        if res.get("ok"):
            met = res.get("metric", {})
            if met.get("id"):
                _met_set(workspace).add(met["id"])
            for t in met.get("tables") or []:
                _tbl_set(workspace).add(t)
        return res

    @mcp.tool(
        name="validate_sql",
        description="Validate a read-only SELECT query against authorizer, retrieval-scope, fanout, and certification checks.",
        annotations=READONLY_ANNOTATIONS,
    )
    def validate_sql(workspace: str, sql: str) -> dict[str, Any]:
        return guardrail_validate_sql(
            workspace,
            sql,
            retrieved_tables=_tbl_set(workspace),
            retrieved_metrics=_met_set(workspace),
            base_dir=base_dir,
        )

    @mcp.tool(
        name="run_sql",
        description="Execute a validated read-only SELECT query with fanout protection, 0-row probe, and provenance.",
        annotations=READONLY_ANNOTATIONS,
    )
    def run_sql(
        workspace: str,
        sql: str,
        allow_warnings: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        return guardrail_run_sql(
            workspace,
            sql,
            allow_warnings=allow_warnings,
            limit=limit,
            retrieved_tables=_tbl_set(workspace),
            retrieved_metrics=_met_set(workspace),
            base_dir=base_dir,
        )

    @mcp.tool(
        name="explain_relationships",
        description="Explain FK selection, rejection guards, multi-evidence confidence, and repair SQL hints (xAI ledger).",
        annotations=READONLY_ANNOTATIONS,
    )
    def explain_relationships(
        workspace: str,
        table_or_term: str | None = None,
        decision: str | None = None,
    ) -> dict[str, Any]:
        res = diag_explain_relationships(
            workspace,
            table_or_term=table_or_term,
            decision=decision,
            base_dir=base_dir,
        )
        if res.get("ok"):
            tbls = _tbl_set(workspace)
            for item in res.get("decisions", []):
                if item.get("source_table"):
                    tbls.add(item["source_table"])
                if item.get("target_table"):
                    tbls.add(item["target_table"])
        return res

    # Expose session state handles for testing & inspection
    setattr(mcp, "retrieved_tables_by_workspace", retrieved_tables_by_workspace)
    setattr(mcp, "retrieved_metrics_by_workspace", retrieved_metrics_by_workspace)
    return mcp
