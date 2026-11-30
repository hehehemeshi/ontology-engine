"""Tests for budget, store confinement/authorizer, and multi-format ingestion."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import unittest

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from ontology_engine.budget import MAX_CHARS, fit
from ontology_engine.ingest import compute_file_sha256, ingest_source
from ontology_engine.store import (
    SecurityBoundaryError,
    connect_readonly,
    connect_rw,
    ensure_single_select,
    inspect_sql,
    list_workspace_summaries,
    validate_workspace_slug,
)
from ontology_engine.xlsx_reader import write_minimal_xlsx

TEST_ROOT = Path(__file__).resolve().parents[1] / ".local" / "test-tmp" / "ingest_store"


class TestIngestAndStore(unittest.TestCase):
    def setUp(self) -> None:
        self.case_root = TEST_ROOT / self._testMethodName
        shutil.rmtree(self.case_root, ignore_errors=True)
        self.local_dir = self.case_root / "local"
        self.src_dir = self.case_root / "sources"
        self.local_dir.mkdir(parents=True, exist_ok=True)
        self.src_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(TEST_ROOT, ignore_errors=True)

    def test_budget_fit_truncation(self) -> None:
        rows = [{"id": i, "text": "x" * 300} for i in range(60)]
        out = fit({"ok": True, "workspace": "demo", "rows": rows}, list_field="rows")
        self.assertTrue(out["truncated"])
        self.assertEqual(out["rows_total"], 60)
        self.assertLess(len(out["rows"]), 60)
        self.assertLessEqual(len(json.dumps(out)), MAX_CHARS)

    def test_workspace_slug_confinement(self) -> None:
        self.assertEqual(validate_workspace_slug("ops_demo-1"), "ops_demo-1")
        for bad in ["../escape", "BadCaps", "has space", "", "a/b"]:
            with self.assertRaises(ValueError):
                validate_workspace_slug(bad)

    def test_csv_leading_zeros_and_idempotent_sha256(self) -> None:
        csv_path = self.src_dir / "codes.csv"
        csv_path.write_text(
            "emp_code,dept_num,amount\n007,10,12.5\n015,20,30.0\n009,10,5.0\n",
            encoding="utf-8",
        )
        pre_sha = compute_file_sha256(csv_path)
        res1 = ingest_source("ws1", csv_path, base_dir=self.local_dir)
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["sources"][0]["skipped"])
        self.assertEqual(pre_sha, compute_file_sha256(csv_path))

        # Second ingest without changes skips via identical SHA-256
        res2 = ingest_source("ws1", csv_path, base_dir=self.local_dir)
        self.assertTrue(res2["sources"][0]["skipped"])
        self.assertEqual(res2["sources"][0]["reason"], "identical_sha256")

        with closing(connect_readonly("ws1", base_dir=self.local_dir, allow_internal_tables=False)) as conn:
            rows = conn.execute("SELECT emp_code, dept_num, amount FROM codes ORDER BY emp_code").fetchall()
            self.assertEqual(rows[0]["emp_code"], "007")
            self.assertEqual(rows[0]["dept_num"], 10)
            self.assertIsInstance(rows[0]["dept_num"], int)

    def test_xlsx_title_row_detection_and_multi_format(self) -> None:
        xlsx_path = self.src_dir / "report.xlsx"
        write_minimal_xlsx(
            xlsx_path,
            {
                "Incidents 2025": [
                    ["Enterprise Monthly Incident Report"],
                    ["ID", "Site Code", "Severity", "Event Date"],
                    [1, "001", "High", dt.date(2025, 1, 15)],
                    [2, "002", "Low", dt.date(2025, 2, 20)],
                ]
            },
        )

        jsonl_path = self.src_dir / "sites.jsonl"
        jsonl_path.write_text(
            '{"site_code": "001", "region": "North"}\n{"site_code": "002", "region": "South"}\n',
            encoding="utf-8",
        )

        sqlite_src = self.src_dir / "legacy.sqlite"
        with closing(sqlite3.connect(sqlite_src)) as sconn:
            with sconn:
                sconn.execute("CREATE TABLE ref_codes (code TEXT, label TEXT)")
                sconn.execute("INSERT INTO ref_codes VALUES ('High', 'P1'), ('Low', 'P3')")

        res = ingest_source("multi", self.src_dir, base_dir=self.local_dir)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["sources"]), 3)

        summaries = list_workspace_summaries(base_dir=self.local_dir)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["tables"], 3)

    def test_sql_authorizer_blocks_writes_and_internal_tables(self) -> None:
        csv_path = self.src_dir / "orders.csv"
        csv_path.write_text("id,amount\n1,100\n", encoding="utf-8")
        ingest_source("secws", csv_path, base_dir=self.local_dir)

        with closing(connect_rw("secws", base_dir=self.local_dir)) as conn:
            # Multi-statement and write statements denied
            with self.assertRaises(SecurityBoundaryError):
                ensure_single_select("DELETE FROM orders")
            with self.assertRaises(SecurityBoundaryError):
                ensure_single_select("SELECT 1; DROP TABLE orders")

            self.assertFalse(inspect_sql(conn, "DELETE FROM orders").ok)
            self.assertFalse(inspect_sql(conn, "SELECT 1; DROP TABLE orders").ok)

            # Internal _catalog_*, _meta_*, sqlite_master denied
            insp_cat = inspect_sql(conn, "SELECT * FROM _catalog_tables")
            self.assertFalse(insp_cat.ok)
            insp_meta = inspect_sql(conn, "SELECT * FROM _meta_sources")
            self.assertFalse(insp_meta.ok)
            insp_sys = inspect_sql(conn, "SELECT * FROM sqlite_master")
            self.assertFalse(insp_sys.ok)

            # Legitimate SELECT passes
            insp_ok = inspect_sql(conn, "SELECT id, amount FROM orders")
            self.assertTrue(insp_ok.ok)
            self.assertEqual(insp_ok.tables, {"orders"})


if __name__ == "__main__":
    unittest.main()
