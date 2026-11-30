"""Tests for v0.3.0 static priors, 5-probe join diagnostics, confidence ledger, and xAI."""
from __future__ import annotations

import asyncio
from contextlib import closing
import csv
import html.parser
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ontology_engine.cli import main as cli_main
from ontology_engine.compiler import compile_ontology, scaffold_ontology
from ontology_engine.diagnostics import explain_relationships, export_xai_html
from ontology_engine.ingest import ingest_source
from ontology_engine.mcp_server import make_server
from ontology_engine.priors import ingest_priors
from ontology_engine.profiler import profile_workspace
from ontology_engine.search import find_join_path, get_term
from ontology_engine.store import connect_readonly

REPO_ROOT = Path(__file__).resolve().parents[1]
BLOCKED_THIRD_PARTY = frozenset(
    {"yaml", "pandas", "numpy", "openpyxl", "pyarrow", "networkx", "mcp", "sentence_transformers", "defusedxml"}
)


class _BlockingFinder:
    def __init__(self, blocked: frozenset[str]) -> None:
        self.blocked = blocked

    def find_spec(self, fullname: str, path=None, target=None):
        top = fullname.split(".")[0]
        if top in self.blocked:
            raise ImportError(f"Blocked third-party import in zero-dep test: {fullname}")
        return None


class _BlockingGuard:
    def __init__(self, blocked: frozenset[str] = BLOCKED_THIRD_PARTY) -> None:
        self.blocked = blocked
        self.finder = _BlockingFinder(blocked)

    def __enter__(self) -> "_BlockingGuard":
        sys.meta_path.insert(0, self.finder)
        return self

    def __exit__(self, *args) -> None:
        if self.finder in sys.meta_path:
            sys.meta_path.remove(self.finder)


class _TagBalanceParser(html.parser.HTMLParser):
    VOID = frozenset({"meta", "link", "br", "hr", "img", "input", "source"})

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.VOID:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"Unmatched </{tag}> (stack tail={self.stack[-3:]})")
        else:
            self.stack.pop()


def _write_csv(path: Path, headers: list[str], rows: list[list[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(rows)


def _call_mcp(server, name: str, args: dict):
    res = asyncio.run(server.call_tool(name, args))
    if isinstance(res, dict):
        return res
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
        return res[1]
    if hasattr(res, "structuredContent") and res.structuredContent:
        return res.structuredContent
    if isinstance(res, list) and res:
        return json.loads(res[0].text)
    raise AssertionError(f"Unexpected MCP response: {res!r}")


class PriorsDiagnosticsAndXAITests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_root = REPO_ROOT / ".local" / "test-tmp" / f"v03_{self._testMethodName}"
        if self.case_root.exists():
            shutil.rmtree(self.case_root)
        self.case_root.mkdir(parents=True, exist_ok=True)
        self.local_dir = self.case_root / ".local"
        self.src_dir = self.case_root / "sources"
        self.priors_dir = self.case_root / "priors"
        self.src_dir.mkdir(parents=True, exist_ok=True)
        self.priors_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        if self.case_root.exists():
            shutil.rmtree(self.case_root, ignore_errors=True)

    def test_1_ddl_views_role_playing_tiebreak_and_cryptic_abbreviations(self) -> None:
        _write_csv(
            self.src_dir / "employees.csv",
            ["emp_id", "full_name"],
            [[1, "Alice"], [2, "Bob"], [3, "Carol"]],
        )
        _write_csv(
            self.src_dir / "customers.csv",
            ["CUST_KEY", "region_name"],
            [[101, "North"], [102, "South"], [103, "West"]],
        )
        _write_csv(
            self.src_dir / "orders.csv",
            ["order_id", "sales_emp_id", "approver_emp_id", "CST_NO", "amount"],
            [
                [10, 1, 2, 101, 50.0],
                [11, 2, 3, 102, 75.0],
                [12, 1, 3, 103, 90.0],
                [13, 3, 2, 101, 120.0],
            ],
        )

        # Cryptic FK dictionary prior + DDL + 3 SQL Views favoring sales_emp_id 3x vs approver_emp_id 1x
        _write_csv(
            self.priors_dir / "data_dictionary.csv",
            ["table_name", "column_name", "description", "is_primary_key", "fk_target_table", "fk_target_column"],
            [
                ["customers", "CUST_KEY", "Enterprise customer surrogate key", "1", "", ""],
                ["orders", "CST_NO", "Customer FK alias", "0", "customers", "CUST_KEY"],
                ["orders", "", "Customer sales orders fact table", "", "", ""],
            ],
        )
        (self.priors_dir / "schema_views.sql").write_text(
            """
            CREATE TABLE dbo.orders (
                order_id INT PRIMARY KEY,
                sales_emp_id INT,
                approver_emp_id INT,
                CONSTRAINT FK_orders_sales_emp FOREIGN KEY (sales_emp_id) REFERENCES dbo.employees(emp_id),
                CONSTRAINT FK_orders_approver_emp FOREIGN KEY (approver_emp_id) REFERENCES dbo.employees(emp_id)
            );
            GO
            CREATE VIEW dbo.v_sales_1 AS SELECT o.order_id, e.full_name FROM dbo.orders o JOIN dbo.employees e ON o.sales_emp_id = e.emp_id;
            GO
            CREATE VIEW dbo.v_sales_2 AS SELECT o.order_id FROM dbo.employees e JOIN dbo.orders o ON e.emp_id = o.sales_emp_id;
            GO
            CREATE VIEW dbo.v_sales_3 AS SELECT o.order_id FROM dbo.orders o INNER JOIN dbo.employees e ON o.sales_emp_id = e.emp_id;
            GO
            CREATE VIEW dbo.v_audit_1 AS SELECT o.order_id FROM dbo.orders o LEFT JOIN dbo.employees e ON o.approver_emp_id = e.emp_id;
            """,
            encoding="utf-8",
        )

        ingest_source("ent", self.src_dir, base_dir=self.local_dir)
        pri_res = ingest_priors("ent", self.priors_dir, base_dir=self.local_dir)
        self.assertTrue(pri_res["ok"])
        self.assertGreaterEqual(pri_res["prior_relationships"], 4)

        prof = profile_workspace("ent", base_dir=self.local_dir)
        self.assertTrue(prof["ok"])
        self.assertEqual(prof["fk_needs_repair"], 0)

        ypath = self.case_root / "ent.yaml"
        scaf = scaffold_ontology("ent", ypath, base_dir=self.local_dir)
        self.assertTrue(scaf["ok"])
        self.assertEqual(scaf["needs_repair_count"], 0)

        compile_ontology("ent", ypath, base_dir=self.local_dir)
        jp = find_join_path("ent", "orders", "employees", base_dir=self.local_dir)
        self.assertTrue(jp["ok"])
        self.assertEqual(jp["steps"][0]["from_column"], "sales_emp_id")
        self.assertGreaterEqual(float(jp["steps"][0]["confidence"]), 0.90)

        term_ord = get_term("ent", "orders", base_dir=self.local_dir)
        emp_rels = [r for r in term_ord["relationships"] if r["target_table"] == "employees"]
        by_col = {r["source_column"]: r for r in emp_rels}
        self.assertTrue(by_col["sales_emp_id"]["is_default"])
        self.assertFalse(by_col["approver_emp_id"]["is_default"])
        cust_rels = [r for r in term_ord["relationships"] if r["target_table"] == "customers"]
        self.assertEqual(len(cust_rels), 1)
        self.assertGreaterEqual(float(cust_rels[0]["confidence"]), 0.85)

    def test_2_broken_join_diagnostics_t2_t3_t4_t5(self) -> None:
        # Build SQLite tables containing T2, T3, T4, and T5 join pathologies
        src_db = self.src_dir / "dirty_erp.sqlite"
        with closing(sqlite3.connect(src_db)) as conn:
            conn.executescript(
                """
                CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT);
                INSERT INTO customers VALUES (101, 'A'), (102, 'B'), (103, 'C'), (104, 'D');

                CREATE TABLE orders_z (order_id INTEGER PRIMARY KEY, customer_id TEXT, total REAL);
                INSERT INTO orders_z VALUES (1, '00101', 10), (2, '00102', 20), (3, '00103', 30), (4, '00104', 40);

                CREATE TABLE incidents (id INTEGER PRIMARY KEY, title TEXT);
                INSERT INTO incidents VALUES (41, 'Bug1'), (42, 'Bug2'), (43, 'Bug3'), (44, 'Bug4');

                CREATE TABLE tickets (ticket_id INTEGER PRIMARY KEY, incident_id TEXT);
                INSERT INTO tickets VALUES (1, 'INC-0041'), (2, 'INC-0042'), (3, 'INC-0043'), (4, 'INC-0044');

                CREATE TABLE invoices (branch_id INTEGER, inv_no INTEGER, doc_total REAL);
                INSERT INTO invoices VALUES (1, 10, 100), (2, 10, 200), (1, 11, 300), (2, 11, 400);

                CREATE TABLE invoice_lines (line_id INTEGER PRIMARY KEY, branch_id INTEGER, inv_no INTEGER, line_amt REAL);
                INSERT INTO invoice_lines VALUES (1, 1, 10, 50), (2, 1, 10, 50), (3, 2, 10, 200), (4, 1, 11, 300);

                CREATE TABLE stale_cust (id INTEGER PRIMARY KEY, seg TEXT);
                INSERT INTO stale_cust VALUES (1, 'S1'), (2, 'S1'), (3, 'S2'), (4, 'S2'), (5, 'S2');

                CREATE TABLE recent_orders (order_id INTEGER PRIMARY KEY, stale_cust_id INTEGER, amt REAL);
                """
            )
            # First 16 orders match stale_cust (1..5); last 4 tail orders (17..20) have stale missing customer IDs (900..903)
            for oid in range(1, 17):
                conn.execute("INSERT INTO recent_orders VALUES (?, ?, ?)", (oid, ((oid - 1) % 5) + 1, 10.0))
            for idx, oid in enumerate(range(17, 21)):
                conn.execute("INSERT INTO recent_orders VALUES (?, ?, ?)", (oid, 900 + idx, 10.0))
            conn.commit()

        (self.priors_dir / "fks.sql").write_text(
            """
            ALTER TABLE orders_z ADD CONSTRAINT fk_oz FOREIGN KEY (customer_id) REFERENCES customers(id);
            ALTER TABLE tickets ADD CONSTRAINT fk_tk FOREIGN KEY (incident_id) REFERENCES incidents(id);
            ALTER TABLE recent_orders ADD CONSTRAINT fk_ro FOREIGN KEY (stale_cust_id) REFERENCES stale_cust(id);
            CREATE VIEW v_inv AS SELECT l.line_id FROM invoice_lines l JOIN invoices i ON l.inv_no = i.inv_no;
            """,
            encoding="utf-8",
        )

        ingest_source("dirty", src_db, base_dir=self.local_dir)
        ingest_priors("dirty", self.priors_dir, base_dir=self.local_dir)
        prof = profile_workspace("dirty", base_dir=self.local_dir)
        self.assertGreaterEqual(prof["fk_needs_repair"], 4)

        expl = explain_relationships("dirty", decision="needs_repair", base_dir=self.local_dir)
        self.assertTrue(expl["ok"])
        by_src = {(d["source_table"], d["source_column"]): d for d in expl["decisions"]}

        # T2: strip_leading_zeros
        self.assertEqual(by_src[("orders_z", "customer_id")]["repair_strategy"], "strip_leading_zeros")
        self.assertGreaterEqual(by_src[("orders_z", "customer_id")]["repaired_containment"], 0.99)
        self.assertIn("LTRIM", by_src[("orders_z", "customer_id")]["repair_sql_hint"])

        # T3: strip_code_prefix
        self.assertEqual(by_src[("tickets", "incident_id")]["repair_strategy"], "strip_code_prefix")
        self.assertGreaterEqual(by_src[("tickets", "incident_id")]["repaired_containment"], 0.99)

        # T4: composite_key_fanout_fix
        self.assertEqual(by_src[("invoice_lines", "inv_no")]["repair_strategy"], "composite_key_fanout_fix")
        self.assertIn("branch_id", by_src[("invoice_lines", "inv_no")]["repair_sql_hint"])

        # T5: stale_extract_audit
        self.assertEqual(by_src[("recent_orders", "stale_cust_id")]["repair_strategy"], "stale_extract_audit")
        self.assertEqual(by_src[("recent_orders", "stale_cust_id")]["rejection_or_issue_code"], "stale_target_extract")

    def test_3_rejected_dense_short_int_guard_trace(self) -> None:
        _write_csv(
            self.src_dir / "channels.csv",
            ["id", "channel_name"],
            [[1, "Web"], [2, "App"], [3, "Store"]],
        )
        _write_csv(
            self.src_dir / "tickets.csv",
            ["ticket_id", "priority_tier"],
            [[100, 1], [101, 2], [102, 3], [103, 1], [104, 2]],
        )
        ingest_source("rej", self.src_dir, base_dir=self.local_dir)
        prof = profile_workspace("rej", base_dir=self.local_dir)
        self.assertEqual(prof["fk_selected"], 0)
        self.assertGreaterEqual(prof["fk_rejected_logged"], 1)

        with closing(connect_readonly("rej", base_dir=self.local_dir, allow_internal_tables=True)) as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM _catalog_fk_decisions WHERE source_table = 'tickets' AND source_column = 'priority_tier' AND target_table = 'channels'"
                )
            ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"], "rejected")
        self.assertEqual(rows[0]["rejection_or_issue_code"], "dense_short_int_guard")

    def test_4_mcp_explain_relationships_and_xai_html_compliance(self) -> None:
        _write_csv(self.src_dir / "customers.csv", ["id", "name"], [[1, "A"], [2, "B"], [3, "C"], [4, "D"]])
        _write_csv(
            self.src_dir / "orders.csv",
            ["order_id", "customer_id", "priority_tier"],
            [[10, 1, 1], [11, 2, 2], [12, 3, 3], [13, 4, 1]],
        )
        (self.priors_dir / "ddl.sql").write_text(
            "ALTER TABLE orders ADD CONSTRAINT fk_ord_cust FOREIGN KEY (customer_id) REFERENCES customers(id);",
            encoding="utf-8",
        )
        ingest_source("xai_ws", self.src_dir, base_dir=self.local_dir)
        ingest_priors("xai_ws", self.priors_dir, base_dir=self.local_dir)
        profile_workspace("xai_ws", base_dir=self.local_dir)

        server = make_server(base_dir=self.local_dir)
        tools = {t.name: t for t in asyncio.run(server.list_tools())}
        self.assertIn("explain_relationships", tools)
        self.assertTrue(tools["explain_relationships"].annotations.readOnlyHint)

        res = _call_mcp(server, "explain_relationships", {"workspace": "xai_ws", "decision": "selected"})
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["decisions"]), 1)
        self.assertEqual(res["decisions"][0]["decision"], "selected")

        html_out = self.case_root / "xai_report.html"
        rc = cli_main(["--local-dir", str(self.local_dir), "explain", "xai_ws", "--html", str(html_out)])
        self.assertEqual(rc, 0)
        text = html_out.read_text(encoding="utf-8")

        # Anti-pattern & design-system verification on exported xAI HTML
        self.assertIn('<style id="ds-tokens">', text)
        self.assertNotIn("\u2014", text)
        self.assertNotIn(" \u2013 ", text)
        self.assertIsNone(re.search(r"text-transform\s*:\s*uppercase", text, re.IGNORECASE))
        self.assertIsNone(re.search(r"font-size\s*:\s*(?:[0-9]|1[0-3])px", text))

        without_tokens = re.sub(r'<style id="ds-tokens">[\s\S]*?</style>', "", text)
        without_tokens = re.sub(r"<script>[\s\S]*?</script>", "", without_tokens)
        self.assertIsNone(re.search(r"(?<!&)#[0-9a-fA-F]{3,8}\b", without_tokens))
        self.assertIsNone(re.search(r"\brgba?\s*\(|\bhsla?\s*\(", without_tokens, re.IGNORECASE))

        parser = _TagBalanceParser()
        parser.feed(text)
        self.assertEqual(parser.errors, [])
        self.assertEqual(parser.stack, [])

    def test_5_pure_stdlib_end_to_end_under_third_party_block(self) -> None:
        _write_csv(self.src_dir / "dim_dept.csv", ["dept_id", "dept_name"], [[1, "Eng"], [2, "Ops"], [3, "Fin"], [4, "HR"]])
        _write_csv(
            self.src_dir / "fact_emp.csv",
            ["emp_id", "dept_id"],
            [[10, 1], [11, 2], [12, 3], [13, 4], [14, 1]],
        )
        (self.priors_dir / "dept.sql").write_text(
            "ALTER TABLE fact_emp ADD CONSTRAINT fk_emp_dept FOREIGN KEY (dept_id) REFERENCES dim_dept(dept_id);",
            encoding="utf-8",
        )

        with _BlockingGuard():
            ing = ingest_source("pure_v3", self.src_dir, base_dir=self.local_dir)
            pri = ingest_priors("pure_v3", self.priors_dir, base_dir=self.local_dir)
            prof = profile_workspace("pure_v3", base_dir=self.local_dir)
            expl = explain_relationships("pure_v3", base_dir=self.local_dir)
            xai_path = self.case_root / "pure_xai.html"
            xres = export_xai_html("pure_v3", xai_path, base_dir=self.local_dir)
            ypath = self.case_root / "pure_v3.yaml"
            scaf = scaffold_ontology("pure_v3", ypath, base_dir=self.local_dir)
            comp = compile_ontology("pure_v3", ypath, base_dir=self.local_dir)

        self.assertTrue(ing["ok"])
        self.assertTrue(pri["ok"])
        self.assertEqual(prof["fk_selected"], 1)
        self.assertTrue(expl["ok"])
        self.assertTrue(xres["ok"])
        self.assertTrue(xai_path.is_file())
        self.assertTrue(scaf["ok"])
        self.assertTrue(comp["ok"])


if __name__ == "__main__":
    unittest.main()
