"""Tests for ontology schema validation, non-destructive scaffold, atomic compile, and OSSIE export."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import shutil
import unittest

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in __import__("sys").path:
    __import__("sys").path.insert(0, SRC_DIR)

from ontology_engine import miniyaml
from ontology_engine.compiler import compile_ontology, export_ossie, scaffold_ontology
from ontology_engine.ingest import ingest_source
from ontology_engine.profiler import profile_workspace
from ontology_engine.schema import OntologyValidationError
from ontology_engine.store import connect_readonly

TEST_ROOT = Path(__file__).resolve().parents[1] / ".local" / "test-tmp" / "compiler_ossie"


class TestCompilerAndOssie(unittest.TestCase):
    def setUp(self) -> None:
        shutil.rmtree(TEST_ROOT, ignore_errors=True)
        TEST_ROOT.mkdir(parents=True, exist_ok=True)
        self.local_dir = TEST_ROOT / "local"
        self.src_dir = TEST_ROOT / "sources"
        self.local_dir.mkdir(parents=True, exist_ok=True)
        self.src_dir.mkdir(parents=True, exist_ok=True)

        (self.src_dir / "customers.csv").write_text("id,name\n1,Alice\n2,Bob\n", encoding="utf-8")
        (self.src_dir / "orders.csv").write_text(
            "order_id,customer_id,status,amount\n10,1,Open,100\n11,2,Closed,200\n",
            encoding="utf-8",
        )
        ingest_source("biz", self.src_dir, base_dir=self.local_dir)
        profile_workspace("biz", base_dir=self.local_dir)

    def tearDown(self) -> None:
        shutil.rmtree(TEST_ROOT, ignore_errors=True)

    def test_scaffold_non_destructive_merge_and_compile(self) -> None:
        yaml_path = TEST_ROOT / "ontology.yaml"
        sc1 = scaffold_ontology("biz", yaml_path, base_dir=self.local_dir)
        self.assertTrue(sc1["ok"])
        self.assertEqual(sc1["terms_total"], 2)

        # Human curates: certify customers, add custom metric, then ingest a new table
        doc = miniyaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        for t in doc["terms"]:
            self.assertEqual(t["status"], "draft")
            if t["id"] == "customers":
                t["status"] = "certified"
                t["description"] = "Curated customer master"
        doc["metrics"] = [
            {
                "id": "open_order_revenue",
                "name": "Open Order Revenue",
                "term_id": "orders",
                "status": "certified",
                "description": "Total amount of open orders",
                "sql": "SELECT SUM(amount) AS total_amount FROM orders WHERE status = 'Open'",
            }
        ]
        yaml_path.write_text(miniyaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

        # Add a 3rd table and re-scaffold
        new_csv = self.src_dir / "products.csv"
        new_csv.write_text("product_id,sku\n1,SKU1\n", encoding="utf-8")
        ingest_source("biz", new_csv, base_dir=self.local_dir)
        profile_workspace("biz", base_dir=self.local_dir)

        sc2 = scaffold_ontology("biz", yaml_path, base_dir=self.local_dir)
        self.assertEqual(sc2["added_terms"], 1)
        merged = miniyaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        cust_term = next(t for t in merged["terms"] if t["id"] == "customers")
        self.assertEqual(cust_term["status"], "certified")
        self.assertEqual(cust_term["description"], "Curated customer master")
        self.assertEqual(len(merged["metrics"]), 1)

        comp = compile_ontology("biz", yaml_path, base_dir=self.local_dir)
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["terms"], 3)
        self.assertEqual(comp["metrics"], 1)

    def test_compile_atomic_rollback_on_bad_metric_sql(self) -> None:
        yaml_path = TEST_ROOT / "ontology.yaml"
        scaffold_ontology("biz", yaml_path, base_dir=self.local_dir)
        compile_ontology("biz", yaml_path, base_dir=self.local_dir)

        # Now corrupt YAML with an unsafe/invalid metric SQL
        bad_doc = miniyaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        bad_doc["metrics"] = [
            {
                "id": "bad_metric",
                "name": "Bad Metric",
                "term_id": "orders",
                "status": "draft",
                "description": "Invalid table",
                "sql": "SELECT COUNT(*) FROM nonexistent_table",
            }
        ]
        yaml_path.write_text(miniyaml.safe_dump(bad_doc, sort_keys=False), encoding="utf-8")

        with self.assertRaises(OntologyValidationError):
            compile_ontology("biz", yaml_path, base_dir=self.local_dir)

        # Previous compiled terms must still be intact
        with closing(connect_readonly("biz", base_dir=self.local_dir, allow_internal_tables=True)) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM _ont_terms").fetchone()[0]
            self.assertEqual(cnt, 2)

    def test_ossie_export_with_multi_table_term_warning(self) -> None:
        # Add sibling versioned tables to create a multi-table term family
        (self.src_dir / "orders_2025.csv").write_text(
            "order_id,customer_id,status,amount\n10,1,Open,100\n", encoding="utf-8"
        )
        (self.src_dir / "orders_2026.csv").write_text(
            "order_id,customer_id,status,amount\n20,2,Open,200\n", encoding="utf-8"
        )
        ingest_source("ossie_ws", self.src_dir, base_dir=self.local_dir)
        profile_workspace("ossie_ws", base_dir=self.local_dir)
        yaml_path = TEST_ROOT / "ossie_ont.yaml"
        scaffold_ontology("ossie_ws", yaml_path, base_dir=self.local_dir)
        compile_ontology("ossie_ws", yaml_path, base_dir=self.local_dir)

        out_dir = TEST_ROOT / "ossie_out"
        exp = export_ossie("ossie_ws", out_dir, base_dir=self.local_dir)
        self.assertTrue(exp["ok"])
        self.assertEqual(len(exp["files"]), 3)
        for fname in ("semantic_model.yaml", "ontology.yaml", "mapping.yaml"):
            self.assertTrue((out_dir / fname).is_file())
        self.assertTrue(any("Multi-table term" in w for w in exp["warnings"]))


if __name__ == "__main__":
    unittest.main()
