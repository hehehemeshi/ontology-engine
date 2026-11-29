"""Tests for profiling, date detection, term families, and FK discovery guards."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import shutil
import unittest

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in __import__("sys").path:
    __import__("sys").path.insert(0, SRC_DIR)

from ontology_engine.ingest import ingest_source
from ontology_engine.profiler import profile_workspace
from ontology_engine.store import connect_readonly, load_catalog

TEST_ROOT = Path(__file__).resolve().parents[1] / ".local" / "test-tmp" / "profiler_fk"


class TestProfilerAndFK(unittest.TestCase):
    def setUp(self) -> None:
        shutil.rmtree(TEST_ROOT, ignore_errors=True)
        TEST_ROOT.mkdir(parents=True, exist_ok=True)
        self.local_dir = TEST_ROOT / "local"
        self.src_dir = TEST_ROOT / "sources"
        self.local_dir.mkdir(parents=True, exist_ok=True)
        self.src_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(TEST_ROOT, ignore_errors=True)

    def test_profile_stats_date_format_and_fk_discovery(self) -> None:
        (self.src_dir / "customers.csv").write_text(
            "id,name,signup_date,status_code\n"
            "1,Alice,2025-01-10,1\n"
            "2,Bob,2025-02-14,2\n"
            "3,Cara,2025-03-01,3\n",
            encoding="utf-8",
        )
        (self.src_dir / "orders.csv").write_text(
            "order_id,customer_id,amount,priority_code\n"
            "101,1,50.0,1\n"
            "102,1,75.0,2\n"
            "103,2,120.0,3\n"
            "104,3,40.0,1\n",
            encoding="utf-8",
        )
        ingest_source("shop", self.src_dir, base_dir=self.local_dir)
        prof = profile_workspace("shop", base_dir=self.local_dir)
        self.assertTrue(prof["ok"])
        self.assertEqual(prof["tables_profiled"], 2)

        with closing(connect_readonly("shop", base_dir=self.local_dir, allow_internal_tables=True)) as conn:
            catalog = load_catalog(conn)
            cust_id = catalog["customers"]["columns"]["id"]
            self.assertTrue(cust_id["is_unique"])
            self.assertTrue(cust_id["is_key_candidate"])
            self.assertEqual(catalog["customers"]["columns"]["signup_date"]["date_format"], "YYYY-MM-DD")

            fks = [dict(r) for r in conn.execute("SELECT * FROM _catalog_fk_candidates")]
            pairs = {(r["source_table"], r["source_column"], r["target_table"], r["target_column"]) for r in fks}
            # Explicit customer_id -> customers.id passes even on tiny 1..3 fixture
            self.assertIn(("orders", "customer_id", "customers", "id"), pairs)
            # Dense short integer guard rejects unrelated status_code <-> priority_code (1..3)
            self.assertNotIn(("orders", "priority_code", "customers", "status_code"), pairs)
            self.assertNotIn(("customers", "status_code", "orders", "priority_code"), pairs)

    def test_term_family_detection_and_cross_copy_guard(self) -> None:
        (self.src_dir / "old_customers.csv").write_text("customer_id,name\n1,Alice\n2,Bob\n", encoding="utf-8")
        (self.src_dir / "new_customers.csv").write_text("customer_id,name\n1,Alice\n2,Bob Jr\n", encoding="utf-8")
        (self.src_dir / "old_orders.csv").write_text("order_id,customer_id,total\n10,1,99\n", encoding="utf-8")
        (self.src_dir / "new_orders.csv").write_text("order_id,customer_id,total\n20,2,55\n", encoding="utf-8")

        ingest_source("fam", self.src_dir, base_dir=self.local_dir)
        prof = profile_workspace("fam", base_dir=self.local_dir)
        self.assertIn("customers", prof["term_families"])
        self.assertIn("orders", prof["term_families"])

        with closing(connect_readonly("fam", base_dir=self.local_dir, allow_internal_tables=True)) as conn:
            fks = [dict(r) for r in conn.execute("SELECT * FROM _catalog_fk_candidates")]
            pairs = {(r["source_table"], r["source_column"], r["target_table"], r["target_column"]) for r in fks}
            # Same tag links allowed
            self.assertIn(("old_orders", "customer_id", "old_customers", "customer_id"), pairs)
            self.assertIn(("new_orders", "customer_id", "new_customers", "customer_id"), pairs)
            # Cross-copy / cross-tag links strictly forbidden
            self.assertNotIn(("old_orders", "customer_id", "new_customers", "customer_id"), pairs)
            self.assertNotIn(("new_orders", "customer_id", "old_customers", "customer_id"), pairs)
            self.assertNotIn(("old_customers", "customer_id", "new_customers", "customer_id"), pairs)

    def test_tiny_domain_and_one_row_text_fk_guard(self) -> None:
        (self.src_dir / "incidents.csv").write_text(
            "inc_no,flag_a,state\nINC-1,Yes,Open\nINC-2,No,Open\n",
            encoding="utf-8",
        )
        (self.src_dir / "investigations.csv").write_text(
            "inv_id,incident_no,is_closed,review_status\nINV-1,INC-1,Yes,Open\n",
            encoding="utf-8",
        )
        ingest_source("tiny", self.src_dir, base_dir=self.local_dir)
        profile_workspace("tiny", base_dir=self.local_dir)

        with closing(connect_readonly("tiny", base_dir=self.local_dir, allow_internal_tables=True)) as conn:
            fks = [dict(r) for r in conn.execute("SELECT * FROM _catalog_fk_candidates")]
            pairs = {(r["source_table"], r["source_column"], r["target_table"], r["target_column"]) for r in fks}
            # Explicit entity-name match (incident_no -> incidents.inc_no? no, incident_no != inc_no, let's check matching name)
            self.assertNotIn(("incidents", "flag_a", "investigations", "is_closed"), pairs)
            self.assertNotIn(("incidents", "state", "investigations", "review_status"), pairs)
            self.assertNotIn(("investigations", "is_closed", "incidents", "flag_a"), pairs)
            self.assertNotIn(("investigations", "review_status", "incidents", "state"), pairs)

        # Verify explicit entity code match passes even on 1-row table
        (self.src_dir / "incident.csv").write_text("no,title\nINC-1,Leak\nINC-2,Spill\n", encoding="utf-8")
        (self.src_dir / "followup.csv").write_text("followup_id,incident_no,approved\nF-1,INC-1,Yes\n", encoding="utf-8")
        ingest_source("tiny2", self.src_dir, base_dir=self.local_dir)
        profile_workspace("tiny2", base_dir=self.local_dir)
        with closing(connect_readonly("tiny2", base_dir=self.local_dir, allow_internal_tables=True)) as conn:
            fks = [dict(r) for r in conn.execute("SELECT * FROM _catalog_fk_candidates")]
            pairs = {(r["source_table"], r["source_column"], r["target_table"], r["target_column"]) for r in fks}
            self.assertIn(("followup", "incident_no", "incident", "no"), pairs)


if __name__ == "__main__":
    unittest.main()
