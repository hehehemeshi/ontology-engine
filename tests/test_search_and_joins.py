"""Tests for hybrid search, offline embedder fallback, join paths, and check_answerable."""
from __future__ import annotations

from pathlib import Path
import shutil
import unittest

import numpy as np
import yaml

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in __import__("sys").path:
    __import__("sys").path.insert(0, SRC_DIR)

from ontology_engine.compiler import compile_ontology, scaffold_ontology
from ontology_engine.ingest import ingest_source
from ontology_engine.profiler import profile_workspace
from ontology_engine.search import (
    build_vectors,
    check_answerable,
    find_join_path,
    get_metric,
    get_term,
    search_ontology,
)

TEST_ROOT = Path(__file__).resolve().parents[1] / ".local" / "test-tmp" / "search_joins"


class _FakeEmbedder:
    model_hash = "fake-hash-v1"

    def encode(self, texts: list[str]) -> np.ndarray:
        out = []
        for t in texts:
            low = t.lower()
            v = [
                1.0 if ("order" in low or "revenue" in low) else 0.0,
                1.0 if "customer" in low else 0.0,
                1.0 if ("region" in low or "site" in low) else 0.0,
                0.1,
            ]
            out.append(v)
        return np.asarray(out, dtype=np.float32)


class TestSearchAndJoins(unittest.TestCase):
    def setUp(self) -> None:
        shutil.rmtree(TEST_ROOT, ignore_errors=True)
        TEST_ROOT.mkdir(parents=True, exist_ok=True)
        self.local_dir = TEST_ROOT / "local"
        self.src_dir = TEST_ROOT / "sources"
        self.local_dir.mkdir(parents=True, exist_ok=True)
        self.src_dir.mkdir(parents=True, exist_ok=True)

        (self.src_dir / "regions.csv").write_text("region_id,region_name\n1,North\n2,South\n", encoding="utf-8")
        (self.src_dir / "customers.csv").write_text(
            "customer_id,region_id,customer_name\n10,1,Alice\n11,2,Bob\n", encoding="utf-8"
        )
        (self.src_dir / "orders.csv").write_text(
            "order_id,customer_id,status,amount\n100,10,Open,50\n101,10,Open,75\n102,11,Closed,25\n",
            encoding="utf-8",
        )
        ingest_source("retail", self.src_dir, base_dir=self.local_dir)
        profile_workspace("retail", base_dir=self.local_dir)
        yaml_path = TEST_ROOT / "ontology.yaml"
        scaffold_ontology("retail", yaml_path, base_dir=self.local_dir)

        doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        for t in doc["terms"]:
            if t["id"] == "customers":
                t["status"] = "certified"
        doc["metrics"] = [
            {
                "id": "open_revenue",
                "name": "Open Revenue",
                "term_id": "orders",
                "status": "certified",
                "description": "Sum of open order revenue",
                "sql": "SELECT SUM(amount) AS revenue FROM orders WHERE status = 'Open'",
            }
        ]
        yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        compile_ontology("retail", yaml_path, base_dir=self.local_dir)

    def tearDown(self) -> None:
        shutil.rmtree(TEST_ROOT, ignore_errors=True)

    def test_lexical_search_and_certified_boost(self) -> None:
        emb_res = build_vectors("retail", base_dir=self.local_dir, embedder=_FakeEmbedder())
        self.assertTrue(emb_res["ok"])
        self.assertFalse(emb_res["lexical_only"])

        res = search_ontology("retail", "customers", base_dir=self.local_dir, embedder=_FakeEmbedder())
        self.assertTrue(res["ok"])
        self.assertGreater(len(res["results"]), 0)
        self.assertEqual(res["results"][0]["id"], "customers")
        self.assertEqual(res["results"][0]["status"], "certified")

        term_res = get_term("retail", "orders", base_dir=self.local_dir)
        self.assertTrue(term_res["ok"])
        self.assertEqual(len(term_res["metrics"]), 1)

        met_res = get_metric("retail", "open_revenue", base_dir=self.local_dir)
        self.assertTrue(met_res["ok"])
        self.assertEqual(met_res["metric"]["tables"], ["orders"])

    def test_join_path_and_fanout_direction(self) -> None:
        # Many-to-one path: orders -> customers -> regions (target keys unique -> no fanout risk)
        jp_m2o = find_join_path("retail", "orders", "regions", base_dir=self.local_dir)
        self.assertTrue(jp_m2o["ok"])
        self.assertEqual(jp_m2o["tables"], ["orders", "customers", "regions"])
        self.assertFalse(jp_m2o["fanout_risk"])

        # Reverse one-to-many path: regions -> orders (traversing one_to_many -> fanout_risk=True)
        jp_o2m = find_join_path("retail", "regions", "orders", base_dir=self.local_dir)
        self.assertTrue(jp_o2m["ok"])
        self.assertTrue(jp_o2m["fanout_risk"])
        self.assertTrue(len(jp_o2m["draft_warnings"]) > 0)

    def test_check_answerable_coverage(self) -> None:
        ans = check_answerable("retail", ["customers", "open revenue", "cryptocurrency_wallet"], base_dir=self.local_dir)
        self.assertTrue(ans["ok"])
        self.assertEqual(len(ans["covered"]), 2)
        self.assertEqual(len(ans["uncovered"]), 1)
        self.assertEqual(ans["uncovered"][0]["concept"], "cryptocurrency_wallet")
        self.assertAlmostEqual(ans["coverage_ratio"], 2 / 3, places=3)


if __name__ == "__main__":
    unittest.main()
