"""Tests for zero-dependency stdlib execution, XXE/zip-bomb guards, miniyaml, and MCP stdio wire protocol."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import importlib.abc
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import unittest
import zipfile

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from ontology_engine import miniyaml
from ontology_engine.compiler import compile_ontology, export_ossie, scaffold_ontology
from ontology_engine.guardrails import run_sql
from ontology_engine.ingest import ingest_source
from ontology_engine.mcp_server import make_server
from ontology_engine.profiler import profile_workspace
from ontology_engine.search import _verify_safe_model_dir, find_join_path, search_ontology
from ontology_engine.store import SecurityBoundaryError, connect_readonly
from ontology_engine.xlsx_reader import read_xlsx_sheets, write_minimal_xlsx

TEST_ROOT = Path(__file__).resolve().parents[1] / ".local" / "test-tmp" / "zero_dep_sec"

BLOCKED_THIRD_PARTY = frozenset(
    {
        "pandas",
        "openpyxl",
        "networkx",
        "numpy",
        "yaml",
        "pyarrow",
        "mcp",
        "defusedxml",
        "sentence_transformers",
    }
)


class _BlockThirdPartyFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, path, target=None):
        top = fullname.split(".", 1)[0]
        if top in BLOCKED_THIRD_PARTY:
            raise ImportError(f"Blocked third-party import in zero-dependency test: {fullname}")
        return None


class _BlockingGuard:
    def __init__(self, extra_block: frozenset[str] = BLOCKED_THIRD_PARTY) -> None:
        self.blocked = extra_block
        self.saved_modules: dict[str, object] = {}
        self.finder = _BlockThirdPartyFinder()

    def __enter__(self):
        for name in list(sys.modules):
            top = name.split(".", 1)[0]
            if top in self.blocked:
                self.saved_modules[name] = sys.modules.pop(name)
        sys.meta_path.insert(0, self.finder)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.finder in sys.meta_path:
            sys.meta_path.remove(self.finder)
        sys.modules.update(self.saved_modules)


class TestZeroDepAndSecurity(unittest.TestCase):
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

    def test_end_to_end_with_third_party_imports_blocked(self) -> None:
        with _BlockingGuard():
            # Create .xlsx, .csv, .jsonl, and .sqlite fixtures
            write_minimal_xlsx(
                self.src_dir / "customers.xlsx",
                {
                    "customers": [
                        ["Customer Directory"],
                        ["customer_id", "customer_name", "signup_date"],
                        [101, "Alice", dt.date(2025, 1, 5)],
                        [102, "Bob", dt.date(2025, 2, 10)],
                    ]
                },
            )
            (self.src_dir / "orders.csv").write_text(
                "order_id,customer_id,status,amount\n1001,101,Open,50.0\n1002,102,Closed,75.0\n",
                encoding="utf-8",
            )
            (self.src_dir / "sites.jsonl").write_text(
                '{"site_code":"001","city":"Austin"}\n{"site_code":"002","city":"Seattle"}\n',
                encoding="utf-8",
            )
            with closing(sqlite3.connect(self.src_dir / "ref.sqlite")) as sconn:
                with sconn:
                    sconn.execute("CREATE TABLE status_ref (code TEXT, label TEXT)")
                    sconn.execute("INSERT INTO status_ref VALUES ('Open','Active'),('Closed','Done')")

            ing = ingest_source("zdep", self.src_dir, base_dir=self.local_dir)
            self.assertTrue(ing["ok"])
            self.assertEqual(len(ing["sources"]), 4)

            prof = profile_workspace("zdep", base_dir=self.local_dir)
            self.assertTrue(prof["ok"])
            self.assertEqual(prof["tables_profiled"], 4)

            yaml_path = self.case_root / "ontology.yaml"
            scaf = scaffold_ontology("zdep", yaml_path, base_dir=self.local_dir)
            self.assertTrue(scaf["ok"])

            comp = compile_ontology("zdep", yaml_path, base_dir=self.local_dir)
            self.assertTrue(comp["ok"])

            srch = search_ontology("zdep", "customers", base_dir=self.local_dir)
            self.assertTrue(srch["ok"])
            self.assertEqual(srch["results"][0]["tables"], ["customers"])

            jp = find_join_path("zdep", "orders", "customers", base_dir=self.local_dir)
            self.assertTrue(jp["ok"])
            self.assertEqual(jp["tables"], ["orders", "customers"])

            sql_res = run_sql("zdep", "SELECT COUNT(*) AS n FROM orders", base_dir=self.local_dir)
            self.assertTrue(sql_res["ok"])
            self.assertEqual(sql_res["rows"][0]["n"], 2)

            ossie = export_ossie("zdep", self.case_root / "ossie", base_dir=self.local_dir)
            self.assertTrue(ossie["ok"])
            self.assertEqual(len(ossie["files"]), 3)

            srv = make_server(base_dir=self.local_dir)
            resp = srv.handle_jsonrpc_message(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_workspaces", "arguments": {}}}
            )
            self.assertIsNotNone(resp)
            self.assertFalse(resp["result"]["isError"])

    def test_xlsx_xxe_zipbomb_dates_rph_and_sparse_cells(self) -> None:
        # 1. XXE / Billion Laughs DOCTYPE/ENTITY rejection
        xxe_xlsx = self.src_dir / "xxe.xlsx"
        write_minimal_xlsx(xxe_xlsx, {"s": [["a"]]})
        bad_xml = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><workbook/>'
        xxe_tampered = self.src_dir / "xxe_tampered.xlsx"
        with zipfile.ZipFile(xxe_xlsx, "r") as zin, zipfile.ZipFile(xxe_tampered, "w") as zout:
            for item in zin.infolist():
                if item.filename == "xl/workbook.xml":
                    zout.writestr(item.filename, bad_xml)
                else:
                    zout.writestr(item.filename, zin.read(item.filename))
        with self.assertRaises(SecurityBoundaryError):
            read_xlsx_sheets(xxe_tampered)

        # 2. Zip-bomb compression ratio (>200x above 1 MiB) rejection
        bomb_xlsx = self.src_dir / "bomb.xlsx"
        write_minimal_xlsx(bomb_xlsx, {"s": [["a"]]})
        huge_xml = b"<sst>" + (b"<si><t>A</t></si>" * 120_000) + b"</sst>"
        bomb_tampered = self.src_dir / "bomb_tampered.xlsx"
        with zipfile.ZipFile(bomb_xlsx, "r") as zin, zipfile.ZipFile(
            bomb_tampered, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
        ) as zout:
            for item in zin.infolist():
                if item.filename == "xl/sharedStrings.xml":
                    zout.writestr(item.filename, huge_xml)
                else:
                    zout.writestr(item.filename, zin.read(item.filename))
        with self.assertRaises(SecurityBoundaryError):
            read_xlsx_sheets(bomb_tampered)

        # 3. Sparse cells, sharedStrings ignoring <rPh>, and 1900 Excel serial dates
        rich_xlsx = self.src_dir / "rich.xlsx"
        with zipfile.ZipFile(rich_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "xl/workbook.xml",
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>',
            )
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Target="/xl/worksheets/sheet1.xml"/></Relationships>',
            )
            zf.writestr(
                "xl/sharedStrings.xml",
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<si><t>Tokyo</t><rPh sb=\"0\" eb=\"5\"><t>PHONETIC</t></rPh></si>"
                "</sst>",
            )
            zf.writestr(
                "xl/styles.xml",
                '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="14" applyNumberFormat="1"/></cellXfs>'
                "</styleSheet>",
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                '<row r="1"><c r="A1" t="inlineStr"><is><t>City</t></is></c><c r="C1" t="inlineStr"><is><t>Date</t></is></c></row>'
                '<row r="2"><c r="A2" t="s"><v>0</v></c><c r="C2" s="1"><v>45658</v></c></row>'
                "</sheetData></worksheet>",
            )
        parsed = read_xlsx_sheets(rich_xlsx)
        self.assertEqual(parsed[0][0], "Data")
        self.assertEqual(parsed[0][1][0], ["City", None, "Date"])
        self.assertEqual(parsed[0][1][1][0], "Tokyo")
        self.assertIsNone(parsed[0][1][1][1])
        self.assertEqual(parsed[0][1][1][2], dt.date(2025, 1, 1))

    def test_miniyaml_security_and_multiline_sql_roundtrip(self) -> None:
        for bad in (
            "cmd: !!python/object/apply:os.system ['echo hi']",
            "a: &anc val\nb: *anc",
            "base: {}\nchild:\n  <<: *base",
        ):
            with self.assertRaises(ValueError):
                miniyaml.safe_load(bad)

        payload = {
            "version": 1,
            "workspace": "demo",
            "terms": [
                {
                    "id": "codes",
                    "name": "Codes",
                    "status": "draft",
                    "synonyms": ["007", "001"],
                    "tables": ["codes"],
                }
            ],
            "metrics": [
                {
                    "id": "m1",
                    "name": "Open Count",
                    "term_id": "codes",
                    "status": "certified",
                    "sql": "SELECT COUNT(*)\nFROM codes\nWHERE code = '007'",
                }
            ],
        }
        dumped = miniyaml.safe_dump(payload, sort_keys=False)
        reloaded = miniyaml.safe_load(dumped)
        self.assertEqual(reloaded["terms"][0]["synonyms"], ["007", "001"])
        self.assertEqual(reloaded["metrics"][0]["sql"], payload["metrics"][0]["sql"])

    def test_mcp_stdio_wire_protocol_and_optional_parquet_guard(self) -> None:
        (self.src_dir / "orders.csv").write_text("order_id,amount\n1,10\n2,20\n", encoding="utf-8")
        ingest_source("wire", self.src_dir / "orders.csv", base_dir=self.local_dir)
        profile_workspace("wire", base_dir=self.local_dir)
        ypath = self.case_root / "wire.yaml"
        scaffold_ontology("wire", ypath, base_dir=self.local_dir)
        compile_ontology("wire", ypath, base_dir=self.local_dir)

        server = make_server(base_dir=self.local_dir)
        frames = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_workspaces", "arguments": {}}},
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "get_term", "arguments": {"workspace": "wire", "term": "orders"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "run_sql", "arguments": {"workspace": "wire", "sql": "SELECT COUNT(*) AS n FROM orders"}},
            },
        ]
        stdin_buf = io.StringIO("\n".join(json.dumps(f) for f in frames) + "\n")
        stdout_buf = io.StringIO()
        server.run(stdin=stdin_buf, stdout=stdout_buf)

        responses = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
        # Notification produces no response -> 6 responses total
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4, 5, 6])
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(len(responses[2]["result"]["tools"]), 9)
        self.assertEqual(responses[5]["result"]["structuredContent"]["rows"][0]["n"], 2)

        # Optional parquet plugin: blocked pyarrow gives clear RuntimeError
        pq_dummy = self.src_dir / "dummy.parquet"
        pq_dummy.write_bytes(b"PAR1")
        with _BlockingGuard(frozenset({"pyarrow"})):
            with self.assertRaises(RuntimeError) as ctx:
                ingest_source("pqblock", pq_dummy, base_dir=self.local_dir)
            self.assertIn("pyarrow", str(ctx.exception))

        # Optional parquet plugin: if pyarrow is present, verify real parquet ingestion
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            return
        real_pq = self.src_dir / "real.parquet"
        pq.write_table(pa.table({"site_code": ["001", "002"], "region": ["North", "South"]}), real_pq)
        pq_res = ingest_source("pqok", real_pq, base_dir=self.local_dir)
        self.assertTrue(pq_res["ok"])
        with closing(connect_readonly("pqok", base_dir=self.local_dir, allow_internal_tables=False)) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM real").fetchone()[0]
            self.assertEqual(cnt, 2)

    def test_verify_safe_model_dir_guards(self) -> None:
        clean_dir = self.case_root / "clean_model"
        clean_dir.mkdir(parents=True, exist_ok=True)
        (clean_dir / "model.safetensors").write_bytes(b"SAFETENSORS_STUB")
        (clean_dir / "config.json").write_text(json.dumps({"model_type": "bert", "hidden_size": 384}), encoding="utf-8")
        (clean_dir / "modules.json").write_text(
            json.dumps(
                [
                    {"idx": 0, "name": "0", "path": "", "type": "sentence_transformers.models.Transformer"},
                    {"idx": 1, "name": "1", "path": "1_Pooling", "type": "sentence_transformers.models.Pooling"},
                ]
            ),
            encoding="utf-8",
        )
        _verify_safe_model_dir(clean_dir)

        # (a1) Reject bundled .py code
        py_dir = self.case_root / "bad_py"
        shutil.copytree(clean_dir, py_dir)
        (py_dir / "evil.py").write_text("print('pwn')", encoding="utf-8")
        with self.assertRaises(SecurityBoundaryError):
            _verify_safe_model_dir(py_dir)

        # (a2) Reject legacy PyTorch .bin / .pt / .pkl pickle weights
        bin_dir = self.case_root / "bad_bin"
        shutil.copytree(clean_dir, bin_dir)
        (bin_dir / "pytorch_model.bin").write_bytes(b"PKL")
        with self.assertRaises(SecurityBoundaryError):
            _verify_safe_model_dir(bin_dir)

        # (b) Reject config.json with _attn_implementation_internal or auto_map
        cfg_dir = self.case_root / "bad_cfg"
        shutil.copytree(clean_dir, cfg_dir)
        (cfg_dir / "config.json").write_text(
            json.dumps({"model_type": "bert", "_attn_implementation_internal": "custom.mod"}),
            encoding="utf-8",
        )
        with self.assertRaises(SecurityBoundaryError):
            _verify_safe_model_dir(cfg_dir)

        auto_dir = self.case_root / "bad_automap"
        shutil.copytree(clean_dir, auto_dir)
        (auto_dir / "config.json").write_text(
            json.dumps({"model_type": "bert", "auto_map": {"AutoModel": "evil.Model"}}),
            encoding="utf-8",
        )
        with self.assertRaises(SecurityBoundaryError):
            _verify_safe_model_dir(auto_dir)

        # (c) Reject modules.json referencing non-sentence_transformers.models.* class
        mod_dir = self.case_root / "bad_mod"
        shutil.copytree(clean_dir, mod_dir)
        (mod_dir / "modules.json").write_text(
            json.dumps([{"idx": 0, "name": "0", "path": "", "type": "os.system"}]),
            encoding="utf-8",
        )
        with self.assertRaises(SecurityBoundaryError):
            _verify_safe_model_dir(mod_dir)


if __name__ == "__main__":
    unittest.main()
