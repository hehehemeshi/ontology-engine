"""Tests for SQL guardrails (retrieval scope, fanout, 0-row probe, provenance) and 8-tool FastMCP."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import unittest

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in __import__("sys").path:
    __import__("sys").path.insert(0, SRC_DIR)

from ontology_engine import miniyaml
from ontology_engine.cli import main as cli_main
from ontology_engine.compiler import compile_ontology, scaffold_ontology
from ontology_engine.guardrails import extract_where_predicates, normalize_sql, run_sql, validate_sql
from ontology_engine.ingest import ingest_source
from ontology_engine.mcp_server import make_server
from ontology_engine.profiler import profile_workspace

TEST_ROOT = Path(__file__).resolve().parents[1] / ".local" / "test-tmp" / "guardrails_mcp"


def _call_mcp_tool(server, name: str, args: dict) -> dict:
    raw = asyncio.run(server.call_tool(name, args))
    # FastMCP returns either (content_blocks, structured_dict) or content_blocks
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
        return raw[1]
    if isinstance(raw, list) and raw:
        return json.loads(raw[0].text)
    raise AssertionError(f"Unexpected MCP tool response: {raw!r}")


class TestGuardrailsAndMcp(unittest.TestCase):
    def setUp(self) -> None:
        shutil.rmtree(TEST_ROOT, ignore_errors=True)
        TEST_ROOT.mkdir(parents=True, exist_ok=True)
        self.local_dir = TEST_ROOT / "local"
        self.src_dir = TEST_ROOT / "sources"
        self.local_dir.mkdir(parents=True, exist_ok=True)
        self.src_dir.mkdir(parents=True, exist_ok=True)

        (self.src_dir / "customers.csv").write_text(
            "id,name,credit_limit\n1,Alice,1000\n2,Bob,2000\n", encoding="utf-8"
        )
        (self.src_dir / "orders.csv").write_text(
            "order_id,customer_id,status,amount\n10,1,Open,50\n11,1,Open,75\n12,2,Closed,25\n",
            encoding="utf-8",
        )
        ingest_source("corp", self.src_dir, base_dir=self.local_dir)
        profile_workspace("corp", base_dir=self.local_dir)
        yaml_path = TEST_ROOT / "ontology.yaml"
        scaffold_ontology("corp", yaml_path, base_dir=self.local_dir)

        doc = miniyaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        for t in doc["terms"]:
            if t["id"] == "customers":
                t["status"] = "certified"
        doc["metrics"] = [
            {
                "id": "open_orders_amt",
                "name": "Open Orders Amount",
                "term_id": "orders",
                "status": "certified",
                "description": "Total amount for Open orders",
                "sql": "SELECT SUM(amount) AS total_amount FROM orders WHERE status = 'Open'",
            }
        ]
        yaml_path.write_text(miniyaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        compile_ontology("corp", yaml_path, base_dir=self.local_dir)

    def tearDown(self) -> None:
        shutil.rmtree(TEST_ROOT, ignore_errors=True)

    def test_normalize_and_where_extraction(self) -> None:
        n1 = normalize_sql("SELECT  SUM(amount)  FROM orders WHERE status='Open' AND amount > 10;")
        n2 = normalize_sql("select sum(amount) from orders where status = 'Open' and amount > 10")
        self.assertEqual(n1, n2)
        preds = extract_where_predicates("SELECT * FROM orders WHERE (status = 'Open') AND amount > 10 GROUP BY status")
        self.assertEqual(preds, ["status = 'Open'", "amount > 10"])

    def test_fanout_warning_cte_bypass_and_zero_row_probe(self) -> None:
        # Fanout: aggregating customers.credit_limit while joining non-unique orders.customer_id
        fan_sql = (
            "SELECT c.name, SUM(c.credit_limit) AS bad_sum "
            "FROM customers c JOIN orders o ON c.id = o.customer_id GROUP BY c.id"
        )
        blocked = run_sql("corp", fan_sql, base_dir=self.local_dir)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["blocked_reason"], "fanout_warning")

        # Pre-aggregated CTE is safe and passes without warnings
        cte_sql = (
            "WITH ord_agg AS (SELECT customer_id, SUM(amount) AS tot FROM orders GROUP BY customer_id) "
            "SELECT c.name, oa.tot FROM customers c JOIN ord_agg oa ON c.id = oa.customer_id ORDER BY c.id"
        )
        ok_cte = run_sql("corp", cte_sql, base_dir=self.local_dir)
        self.assertTrue(ok_cte["ok"])
        self.assertEqual(ok_cte["warnings"] if "warnings" in ok_cte else ok_cte["fanout_warnings"], [])

        # 0-row literal filter probe on wrong case ('open' vs 'Open')
        zero_res = run_sql("corp", "SELECT * FROM orders WHERE status = 'open'", base_dir=self.local_dir)
        self.assertFalse(zero_res["ok"])
        self.assertEqual(zero_res["blocked_reason"], "empty_result_probe")
        self.assertEqual(zero_res["filter_probes"][0]["case_insensitive_matches"], ["Open"])

        # allow_warnings=True accepts 0 rows cleanly
        zero_ok = run_sql(
            "corp", "SELECT * FROM orders WHERE status = 'open'", allow_warnings=True, base_dir=self.local_dir
        )
        self.assertTrue(zero_ok["ok"])
        self.assertEqual(zero_ok["row_count"], 0)

    def test_three_tier_metric_provenance_and_draft_disclosure(self) -> None:
        # Tier 1: executed verbatim
        r_exec = run_sql(
            "corp", "SELECT SUM(amount) AS total_amount FROM orders WHERE status = 'Open'", base_dir=self.local_dir
        )
        self.assertTrue(r_exec["ok"])
        self.assertEqual([m["id"] for m in r_exec["metrics_provenance"]["executed"]], ["open_orders_amt"])
        self.assertTrue(r_exec["certification"]["has_draft_dependencies"])  # orders term is draft

        # Tier 2: referenced (same tables + metric's WHERE clause present in different query)
        r_ref = run_sql(
            "corp",
            "SELECT customer_id, COUNT(*) AS cnt FROM orders WHERE status = 'Open' GROUP BY customer_id",
            base_dir=self.local_dir,
        )
        self.assertTrue(r_ref["ok"])
        self.assertEqual([m["id"] for m in r_ref["metrics_provenance"]["referenced"]], ["open_orders_amt"])

        # Tier 3: retrieved (only viewed via get_metric, not reproduced in SQL)
        r_ret = run_sql(
            "corp",
            "SELECT order_id FROM orders",
            retrieved_metrics={"open_orders_amt"},
            base_dir=self.local_dir,
        )
        self.assertTrue(r_ret["ok"])
        self.assertEqual([m["id"] for m in r_ret["metrics_provenance"]["retrieved"]], ["open_orders_amt"])

    def test_mcp_9_tools_and_session_retrieval_gate(self) -> None:
        server = make_server(base_dir=self.local_dir)
        tools = asyncio.run(server.list_tools())
        self.assertEqual(
            {t.name for t in tools},
            {
                "list_workspaces",
                "check_answerable",
                "search_ontology",
                "get_term",
                "find_join_path",
                "get_metric",
                "validate_sql",
                "run_sql",
                "explain_relationships",
            },
        )
        for t in tools:
            self.assertTrue(t.annotations.readOnlyHint)
            self.assertFalse(t.annotations.destructiveHint)

        ws_list = _call_mcp_tool(server, "list_workspaces", {})
        self.assertTrue(ws_list["ok"])
        self.assertEqual(ws_list["workspaces"][0]["workspace"], "corp")

        # Unretrieved table is blocked!
        blocked = _call_mcp_tool(server, "run_sql", {"workspace": "corp", "sql": "SELECT * FROM orders"})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["blocked_reason"], "unretrieved_tables")

        # Retrieve orders via get_term -> now allowed!
        _call_mcp_tool(server, "get_term", {"workspace": "corp", "term": "orders"})
        met = _call_mcp_tool(server, "get_metric", {"workspace": "corp", "metric": "open_orders_amt"})
        self.assertTrue(met["ok"])
        allowed = _call_mcp_tool(server, "run_sql", {"workspace": "corp", "sql": "SELECT order_id FROM orders"})
        self.assertTrue(allowed["ok"])
        self.assertEqual(allowed["row_count"], 3)

    def test_typo_suggestions_and_cli_smoke(self) -> None:
        bad = validate_sql("corp", "SELECT * FROM ordres", base_dir=self.local_dir)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["blocked_reason"], "sql_error")
        self.assertTrue(any("orders" in s for s in bad["suggestions"]))

        rc = cli_main(["--local-dir", str(self.local_dir), "workspaces"])
        self.assertEqual(rc, 0)
        rc_sql = cli_main(
            ["--local-dir", str(self.local_dir), "sql", "corp", "SELECT COUNT(*) AS n FROM orders"]
        )
        self.assertEqual(rc_sql, 0)


if __name__ == "__main__":
    unittest.main()
