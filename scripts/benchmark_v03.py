"""Genuine live SQLite benchmark suite and ablation runner for ontology-engine v0.3.0."""
from __future__ import annotations

import argparse
from contextlib import closing
import csv
import datetime as dt
import html as html_lib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ontology_engine.compiler import compile_ontology, scaffold_ontology
from ontology_engine.diagnostics import DESIGN_SYSTEM_TOKENS_CSS, export_xai_html
from ontology_engine.ingest import ingest_source
from ontology_engine.priors import ingest_priors
from ontology_engine.profiler import _type_group, profile_workspace
from ontology_engine.store import connect_readonly, quote_ident

Edge = tuple[str, str, str, str]


def _write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(rows)


def _eval_b0_naive_overlap(workspace: str, base_dir: Path) -> tuple[set[Edge], dict[tuple[str, str], str]]:
    """Baseline B0: naive column overlap >= 0.80 with compatible affinity, no guards, no priors."""
    edges: set[Edge] = set()
    defaults: dict[tuple[str, str], str] = {}
    with closing(connect_readonly(workspace, base_dir=base_dir, allow_internal_tables=True)) as conn:
        cols_by_tbl: dict[str, list[dict[str, Any]]] = {}
        for r in conn.execute("SELECT * FROM _catalog_columns ORDER BY table_name, column_name"):
            cols_by_tbl.setdefault(r["table_name"], []).append(dict(r))

        all_cols = [(tbl, c) for tbl, clist in sorted(cols_by_tbl.items()) for c in clist]
        tgt_cols = [
            (tbl, c)
            for tbl, c in all_cols
            if (c["is_key_candidate"] or c["is_unique"]) and c["non_null_count"] > 0 and c["distinct_count"] > 0
        ]
        for stbl, sc in all_cols:
            if sc["non_null_count"] <= 0 or sc["distinct_count"] <= 0:
                continue
            stg = _type_group(sc["sqlite_type"])
            for ttbl, tc in tgt_cols:
                if stbl == ttbl and sc["column_name"] == tc["column_name"]:
                    continue
                if stg != _type_group(tc["sqlite_type"]):
                    continue
                qst = quote_ident(stbl)
                qsc = quote_ident(sc["column_name"])
                qtt = quote_ident(ttbl)
                qtc = quote_ident(tc["column_name"])
                inter = int(
                    conn.execute(
                        f"""SELECT COUNT(*) FROM (
                                SELECT DISTINCT {qsc} FROM {qst} WHERE {qsc} IS NOT NULL
                                INTERSECT
                                SELECT DISTINCT {qtc} FROM {qtt} WHERE {qtc} IS NOT NULL
                            )"""
                    ).fetchone()[0]
                )
                if inter / sc["distinct_count"] >= 0.80:
                    edges.add((stbl, sc["column_name"], ttbl, tc["column_name"]))
                    pair = (stbl, ttbl)
                    if pair not in defaults:
                        defaults[pair] = sc["column_name"]
    return edges, defaults


def _precision_recall_f1(pred: set[Edge], gold: set[Edge]) -> tuple[float, float, float]:
    if not pred and not gold:
        return 1.0, 1.0, 1.0
    tp = len(pred & gold)
    prec = tp / len(pred) if pred else 0.0
    rec = tp / len(gold) if gold else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    return round(prec, 4), round(rec, 4), round(f1, 4)


def _setup_scenarios(tmp_root: Path) -> list[dict[str, Any]]:
    scenarios: list[dict[str, Any]] = []

    # S1: Clean Retail
    s1 = tmp_root / "s1_clean_retail"
    (s1 / "src").mkdir(parents=True, exist_ok=True)
    s1_db = s1 / "src" / "retail.sqlite"
    with closing(sqlite3.connect(s1_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, segment TEXT);
            CREATE TABLE products (product_id INTEGER PRIMARY KEY, category TEXT);
            CREATE TABLE stores (store_id INTEGER PRIMARY KEY, region TEXT);
            CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER, store_id INTEGER, amt REAL);
            CREATE TABLE order_items (line_id INTEGER PRIMARY KEY, order_id INTEGER, product_id INTEGER, qty INTEGER);
            """
        )
        conn.executemany("INSERT INTO customers VALUES (?, ?)", [(i, f"Seg{i%3}") for i in range(1, 21)])
        conn.executemany("INSERT INTO products VALUES (?, ?)", [(100 + i, f"Cat{i%4}") for i in range(1, 16)])
        conn.executemany("INSERT INTO stores VALUES (?, ?)", [(50 + i, f"Reg{i%3}") for i in range(1, 7)])
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?)",
            [(1000 + i, ((i - 1) % 20) + 1, 50 + ((i - 1) % 6) + 1, round(25.37 * i, 2)) for i in range(1, 61)],
        )
        conn.executemany(
            "INSERT INTO order_items VALUES (?, ?, ?, ?)",
            [(5000 + i, 1000 + ((i - 1) % 60) + 1, 100 + ((i - 1) % 15) + 1, (i % 5) + 1) for i in range(1, 101)],
        )
        conn.commit()
    (s1 / "priors").mkdir(parents=True, exist_ok=True)
    (s1 / "priors" / "ddl.sql").write_text(
        """
        ALTER TABLE orders ADD CONSTRAINT fk_o_c FOREIGN KEY (customer_id) REFERENCES customers(customer_id);
        ALTER TABLE orders ADD CONSTRAINT fk_o_s FOREIGN KEY (store_id) REFERENCES stores(store_id);
        ALTER TABLE order_items ADD CONSTRAINT fk_oi_o FOREIGN KEY (order_id) REFERENCES orders(order_id);
        ALTER TABLE order_items ADD CONSTRAINT fk_oi_p FOREIGN KEY (product_id) REFERENCES products(product_id);
        """,
        encoding="utf-8",
    )
    scenarios.append(
        {
            "id": "S1",
            "name": "Clean Retail Star Schema",
            "src": s1_db,
            "priors": s1 / "priors",
            "gold_clean": {
                ("orders", "customer_id", "customers", "customer_id"),
                ("orders", "store_id", "stores", "store_id"),
                ("order_items", "order_id", "orders", "order_id"),
                ("order_items", "product_id", "products", "product_id"),
            },
            "gold_repair": set(),
            "gold_defaults": {},
            "gold_rejects": set(),
        }
    )

    # S2: Cryptic Legacy Abbreviations + Data Dictionary
    s2 = tmp_root / "s2_cryptic_dict"
    (s2 / "src").mkdir(parents=True, exist_ok=True)
    (s2 / "priors").mkdir(parents=True, exist_ok=True)
    s2_db = s2 / "src" / "legacy.sqlite"
    with closing(sqlite3.connect(s2_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE dim_cust (cust_key TEXT PRIMARY KEY, tier TEXT);
            CREATE TABLE dim_branch (brn_id TEXT PRIMARY KEY, city TEXT);
            CREATE TABLE dim_item (item_pk INTEGER PRIMARY KEY, dept TEXT);
            CREATE TABLE fct_txn (txn_id INTEGER PRIMARY KEY, cst_no TEXT, br_cd TEXT, prd_sk INTEGER, status_cd INTEGER);
            """
        )
        conn.executemany("INSERT INTO dim_cust VALUES (?, ?)", [(f"C{100+i}", f"T{i%3}") for i in range(1, 15)])
        conn.executemany("INSERT INTO dim_branch VALUES (?, ?)", [(f"B{10+i}", f"City{i}") for i in range(1, 9)])
        conn.executemany("INSERT INTO dim_item VALUES (?, ?)", [(300 + i, f"D{i%3}") for i in range(1, 13)])
        conn.executemany(
            "INSERT INTO fct_txn VALUES (?, ?, ?, ?, ?)",
            [
                (9000 + i, f"C{100 + ((i - 1) % 14) + 1}", f"B{10 + ((i - 1) % 8) + 1}", 300 + ((i - 1) % 12) + 1, (i % 3) + 1)
                for i in range(1, 45)
            ],
        )
        conn.commit()
    _write_csv(
        s2 / "priors" / "dict.csv",
        ["table_name", "column_name", "description", "is_primary_key", "fk_target_table", "fk_target_column"],
        [
            ["dim_cust", "cust_key", "Surrogate customer key", "1", "", ""],
            ["dim_branch", "brn_id", "Branch code", "1", "", ""],
            ["dim_item", "item_pk", "Product SKU integer key", "1", "", ""],
            ["fct_txn", "cst_no", "Cryptic customer FK", "0", "dim_cust", "cust_key"],
            ["fct_txn", "br_cd", "Cryptic branch FK", "0", "dim_branch", "brn_id"],
            ["fct_txn", "prd_sk", "Cryptic item FK", "0", "dim_item", "item_pk"],
        ],
    )
    scenarios.append(
        {
            "id": "S2",
            "name": "Cryptic Abbreviations + Dictionary Prior",
            "src": s2_db,
            "priors": s2 / "priors",
            "gold_clean": {
                ("fct_txn", "cst_no", "dim_cust", "cust_key"),
                ("fct_txn", "br_cd", "dim_branch", "brn_id"),
                ("fct_txn", "prd_sk", "dim_item", "item_pk"),
            },
            "gold_repair": set(),
            "gold_defaults": {},
            "gold_rejects": set(),
        }
    )

    # S3: Dual Role-Playing FKs + SQL Views Mining (sales_emp_id vs approver_emp_id, origin_wh_id vs dest_wh_id)
    s3 = tmp_root / "s3_role_playing"
    (s3 / "src").mkdir(parents=True, exist_ok=True)
    (s3 / "priors").mkdir(parents=True, exist_ok=True)
    s3_db = s3 / "src" / "role_playing.sqlite"
    with closing(sqlite3.connect(s3_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE employees (emp_id INTEGER PRIMARY KEY, emp_name TEXT);
            CREATE TABLE warehouses (wh_id INTEGER PRIMARY KEY, wh_name TEXT);
            CREATE TABLE orders (order_id INTEGER PRIMARY KEY, approver_emp_id INTEGER, sales_emp_id INTEGER, net_amt REAL);
            CREATE TABLE shipments (ship_id INTEGER PRIMARY KEY, dest_wh_id INTEGER, origin_wh_id INTEGER, weight REAL);
            """
        )
        conn.executemany("INSERT INTO employees VALUES (?, ?)", [(100 + i, f"Emp{i}") for i in range(1, 11)])
        conn.executemany("INSERT INTO warehouses VALUES (?, ?)", [(200 + i, f"WH{i}") for i in range(1, 7)])
        # Intentionally ensure approver_emp_id & dest_wh_id have 100% row match & sort alphabetically first,
        # while sales_emp_id & origin_wh_id have 1 NULL (95% row match) yet dominate 4 production Views vs 1!
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?)",
            [
                (1000 + i, 100 + ((i - 1) % 10) + 1, None if i == 1 else 100 + ((i - 1) % 10) + 1, round(50.25 + i, 2))
                for i in range(1, 21)
            ],
        )
        conn.executemany(
            "INSERT INTO shipments VALUES (?, ?, ?, ?)",
            [
                (2000 + i, 200 + ((i - 1) % 6) + 1, None if i == 1 else 200 + ((i - 1) % 6) + 1, round(12.5 + i, 2))
                for i in range(1, 21)
            ],
        )
        conn.commit()
    (s3 / "priors" / "views.sql").write_text(
        """
        ALTER TABLE orders ADD CONSTRAINT fk_o_sales FOREIGN KEY (sales_emp_id) REFERENCES employees(emp_id);
        ALTER TABLE orders ADD CONSTRAINT fk_o_appr FOREIGN KEY (approver_emp_id) REFERENCES employees(emp_id);
        ALTER TABLE shipments ADD CONSTRAINT fk_s_orig FOREIGN KEY (origin_wh_id) REFERENCES warehouses(wh_id);
        ALTER TABLE shipments ADD CONSTRAINT fk_s_dest FOREIGN KEY (dest_wh_id) REFERENCES warehouses(wh_id);
        GO
        CREATE VIEW v_rev_1 AS SELECT o.order_id FROM orders o JOIN employees e ON o.sales_emp_id = e.emp_id;
        GO
        CREATE VIEW v_rev_2 AS SELECT o.order_id FROM employees e JOIN orders o ON e.emp_id = o.sales_emp_id;
        GO
        CREATE VIEW v_rev_3 AS SELECT o.order_id FROM orders o JOIN employees e ON o.sales_emp_id = e.emp_id;
        GO
        CREATE VIEW v_rev_4 AS SELECT o.order_id FROM orders o JOIN employees e ON o.sales_emp_id = e.emp_id;
        GO
        CREATE VIEW v_audit_appr AS SELECT o.order_id FROM orders o JOIN employees e ON o.approver_emp_id = e.emp_id;
        GO
        CREATE VIEW v_ship_1 AS SELECT s.ship_id FROM shipments s JOIN warehouses w ON s.origin_wh_id = w.wh_id;
        GO
        CREATE VIEW v_ship_2 AS SELECT s.ship_id FROM warehouses w JOIN shipments s ON w.wh_id = s.origin_wh_id;
        GO
        CREATE VIEW v_ship_3 AS SELECT s.ship_id FROM shipments s JOIN warehouses w ON s.origin_wh_id = w.wh_id;
        GO
        CREATE VIEW v_ship_dest AS SELECT s.ship_id FROM shipments s JOIN warehouses w ON s.dest_wh_id = w.wh_id;
        """,
        encoding="utf-8",
    )
    scenarios.append(
        {
            "id": "S3",
            "name": "Dual Role-Playing FKs + SQL Views Mining",
            "src": s3_db,
            "priors": s3 / "priors",
            "gold_clean": {
                ("orders", "sales_emp_id", "employees", "emp_id"),
                ("orders", "approver_emp_id", "employees", "emp_id"),
                ("shipments", "origin_wh_id", "warehouses", "wh_id"),
                ("shipments", "dest_wh_id", "warehouses", "wh_id"),
            },
            "gold_repair": set(),
            "gold_defaults": {
                ("orders", "employees"): "sales_emp_id",
                ("shipments", "warehouses"): "origin_wh_id",
            },
            "gold_rejects": set(),
        }
    )

    # S4: Dirty Keys (T1 CHAR padding/case, T2 leading zeros vs INT, T3 prefix INC- vs INT)
    s4 = tmp_root / "s4_dirty_keys"
    (s4 / "src").mkdir(parents=True, exist_ok=True)
    (s4 / "priors").mkdir(parents=True, exist_ok=True)
    s4_db = s4 / "src" / "dirty.sqlite"
    with closing(sqlite3.connect(s4_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE branches (branch_code TEXT PRIMARY KEY, bname TEXT);
            CREATE TABLE orders_pad (order_id INTEGER PRIMARY KEY, branch_code TEXT, amt REAL);
            CREATE TABLE customers (id INTEGER PRIMARY KEY, cname TEXT);
            CREATE TABLE orders_zero (order_id INTEGER PRIMARY KEY, customer_id TEXT, amt REAL);
            CREATE TABLE incidents (id INTEGER PRIMARY KEY, summary TEXT);
            CREATE TABLE tickets (ticket_id INTEGER PRIMARY KEY, incident_id TEXT, sev TEXT);
            """
        )
        conn.executemany("INSERT INTO branches VALUES (?, ?)", [(f"BR0{i}", f"Branch {i}") for i in range(1, 7)])
        conn.executemany(
            "INSERT INTO orders_pad VALUES (?, ?, ?)",
            [(1000 + i, f"br0{((i - 1) % 6) + 1}    ", round(15.25 * i, 2)) for i in range(1, 19)],
        )
        conn.executemany("INSERT INTO customers VALUES (?, ?)", [(100 + i, f"Cust{i}") for i in range(1, 9)])
        conn.executemany(
            "INSERT INTO orders_zero VALUES (?, ?, ?)",
            [(2000 + i, f"00{100 + ((i - 1) % 8) + 1}", round(20.15 * i, 2)) for i in range(1, 25)],
        )
        conn.executemany("INSERT INTO incidents VALUES (?, ?)", [(40 + i, f"Inc{i}") for i in range(1, 9)])
        conn.executemany(
            "INSERT INTO tickets VALUES (?, ?, ?)",
            [(3000 + i, f"INC-00{40 + ((i - 1) % 8) + 1}", "High") for i in range(1, 17)],
        )
        conn.commit()
    (s4 / "priors" / "dirty_ddl.sql").write_text(
        """
        ALTER TABLE orders_pad ADD CONSTRAINT fk_pad FOREIGN KEY (branch_code) REFERENCES branches(branch_code);
        ALTER TABLE orders_zero ADD CONSTRAINT fk_zero FOREIGN KEY (customer_id) REFERENCES customers(id);
        ALTER TABLE tickets ADD CONSTRAINT fk_inc FOREIGN KEY (incident_id) REFERENCES incidents(id);
        """,
        encoding="utf-8",
    )
    scenarios.append(
        {
            "id": "S4",
            "name": "Dirty Keys (T1 Trim/Case, T2 Leading Zero, T3 Prefix)",
            "src": s4_db,
            "priors": s4 / "priors",
            "gold_clean": set(),
            "gold_repair": {
                ("orders_pad", "branch_code", "branches", "branch_code"),
                ("orders_zero", "customer_id", "customers", "id"),
                ("tickets", "incident_id", "incidents", "id"),
            },
            "gold_defaults": {},
            "gold_rejects": set(),
        }
    )

    # S5: Multi-Branch Composite-Key Fanout (T4)
    s5 = tmp_root / "s5_composite_fanout"
    (s5 / "src").mkdir(parents=True, exist_ok=True)
    (s5 / "priors").mkdir(parents=True, exist_ok=True)
    s5_db = s5 / "src" / "composite.sqlite"
    with closing(sqlite3.connect(s5_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE branches (branch_id INTEGER PRIMARY KEY, bname TEXT);
            CREATE TABLE invoices (branch_id INTEGER, inv_no INTEGER, total_amt REAL);
            CREATE TABLE invoice_lines (line_id INTEGER PRIMARY KEY, branch_id INTEGER, inv_no INTEGER, line_amt REAL);
            """
        )
        conn.executemany("INSERT INTO branches VALUES (?, ?)", [(1, "North"), (2, "South"), (3, "West")])
        inv_rows = [(b, inv, 100.0 * inv) for b in (1, 2, 3) for inv in range(1001, 1007)]
        conn.executemany("INSERT INTO invoices VALUES (?, ?, ?)", inv_rows)
        line_rows = []
        lid = 1
        for b in (1, 2, 3):
            for inv in range(1001, 1007):
                line_rows.append((lid, b, inv, 40.0 * inv))
                line_rows.append((lid + 1, b, inv, 60.0 * inv))
                lid += 2
        conn.executemany("INSERT INTO invoice_lines VALUES (?, ?, ?, ?)", line_rows)
        conn.commit()
    (s5 / "priors" / "comp.sql").write_text(
        """
        ALTER TABLE invoices ADD CONSTRAINT fk_inv_br FOREIGN KEY (branch_id) REFERENCES branches(branch_id);
        ALTER TABLE invoice_lines ADD CONSTRAINT fk_il_br FOREIGN KEY (branch_id) REFERENCES branches(branch_id);
        CREATE VIEW v_inv_lines_bad AS
        SELECT il.line_id, i.total_amt FROM invoice_lines il JOIN invoices i ON il.inv_no = i.inv_no;
        """,
        encoding="utf-8",
    )
    scenarios.append(
        {
            "id": "S5",
            "name": "Multi-Branch Composite-Key Fanout (T4)",
            "src": s5_db,
            "priors": s5 / "priors",
            "gold_clean": {
                ("invoices", "branch_id", "branches", "branch_id"),
                ("invoice_lines", "branch_id", "branches", "branch_id"),
            },
            "gold_repair": {
                ("invoice_lines", "inv_no", "invoices", "inv_no"),
            },
            "gold_defaults": {},
            "gold_rejects": set(),
        }
    )

    # S6: Stale Dimension Tail Extract (T5) + Short-Int 1..3 & old_/new_ Copy Traps
    s6 = tmp_root / "s6_stale_and_traps"
    (s6 / "src").mkdir(parents=True, exist_ok=True)
    (s6 / "priors").mkdir(parents=True, exist_ok=True)
    s6_db = s6 / "src" / "traps.sqlite"
    with closing(sqlite3.connect(s6_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, segment TEXT);
            CREATE TABLE old_customers (customer_id INTEGER PRIMARY KEY, segment TEXT);
            CREATE TABLE channels (id INTEGER PRIMARY KEY, ch_name TEXT);
            CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER, priority_tier INTEGER, region_num INTEGER, amt REAL);
            """
        )
        conn.executemany("INSERT INTO customers VALUES (?, ?)", [(i, f"Seg{i}") for i in range(101, 111)])
        conn.executemany("INSERT INTO old_customers VALUES (?, ?)", [(i, f"OldSeg{i}") for i in range(101, 111)])
        conn.executemany("INSERT INTO channels VALUES (?, ?)", [(1, "Web"), (2, "Mobile"), (3, "Retail")])
        ord_rows = []
        for oid in range(1, 21):
            cust_id = 101 + ((oid - 1) % 10) if oid <= 16 else 900 + oid
            ord_rows.append((oid, cust_id, ((oid - 1) % 3) + 1, ((oid - 1) % 3) + 1, 50.0 + oid))
        conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?)", ord_rows)
        conn.commit()
    (s6 / "priors" / "traps.sql").write_text(
        "ALTER TABLE orders ADD CONSTRAINT fk_ord_cust FOREIGN KEY (customer_id) REFERENCES customers(customer_id);",
        encoding="utf-8",
    )
    scenarios.append(
        {
            "id": "S6",
            "name": "Stale Tail Extract (T5) + Short-Int & Copy Traps",
            "src": s6_db,
            "priors": s6 / "priors",
            "gold_clean": set(),
            "gold_repair": {
                ("orders", "customer_id", "customers", "customer_id"),
            },
            "gold_defaults": {},
            "gold_rejects": {
                ("orders", "priority_tier", "channels", "id"),
                ("orders", "region_num", "channels", "id"),
                ("customers", "customer_id", "old_customers", "customer_id"),
                ("old_customers", "customer_id", "customers", "customer_id"),
            },
        }
    )

    return scenarios


def _run_internal_benchmark(tmp_root: Path) -> dict[str, Any]:
    scenarios = _setup_scenarios(tmp_root)
    per_scenario: list[dict[str, Any]] = []

    methods = ("B0", "B1", "B2_strict", "B2_full")
    agg: dict[str, dict[str, float]] = {
        m: {
            "tp": 0,
            "fp": 0,
            "fn": 0,
            "ms": 0.0,
            "rp_hit": 0,
            "rp_tot": 0,
            "rep_hit": 0,
            "rep_tot": 0,
            "rej_hit": 0,
            "rej_tot": 0,
        }
        for m in methods
    }

    for sc in scenarios:
        sid = sc["id"]
        gold_all = sc["gold_clean"] | sc["gold_repair"]
        gold_clean = sc["gold_clean"]
        gold_repair = sc["gold_repair"]
        gold_defaults = sc["gold_defaults"]
        gold_rejects = sc["gold_rejects"]

        # 1. Workspace for B0 & B1 (no priors, no diagnostics)
        ws_b1 = f"bench_{sid.lower()}_b1"
        loc_b1 = tmp_root / ws_b1
        t0 = time.perf_counter()
        ingest_source(ws_b1, sc["src"], base_dir=loc_b1)
        profile_workspace(ws_b1, base_dir=loc_b1, use_priors=False, enable_diagnostics=False)
        yaml_b1 = tmp_root / f"{ws_b1}.yaml"
        scaffold_ontology(ws_b1, yaml_b1, base_dir=loc_b1)
        b1_ms = (time.perf_counter() - t0) * 1000.0

        # B0 evaluated cleanly on ingested catalog
        t0_b0 = time.perf_counter()
        b0_edges, b0_defs = _eval_b0_naive_overlap(ws_b1, loc_b1)
        b0_ms = (time.perf_counter() - t0_b0) * 1000.0

        with closing(connect_readonly(ws_b1, base_dir=loc_b1, allow_internal_tables=True)) as conn:
            b1_edges = {
                (r["source_table"], r["source_column"], r["target_table"], r["target_column"])
                for r in conn.execute("SELECT * FROM _catalog_fk_candidates")
            }
        # B1 defaults from scaffold
        b1_defs: dict[tuple[str, str], str] = {}
        from ontology_engine import miniyaml
        doc_b1 = miniyaml.safe_load(yaml_b1.read_text(encoding="utf-8"))
        for r in doc_b1.get("relationships", []):
            if r.get("is_default"):
                b1_defs[(r["source_table"], r["target_table"])] = r["source_column"]

        # 2. Workspace for B2 (priors + diagnostics enabled)
        ws_b2 = f"bench_{sid.lower()}_b2"
        loc_b2 = tmp_root / ws_b2
        t0_b2 = time.perf_counter()
        ingest_source(ws_b2, sc["src"], base_dir=loc_b2)
        ingest_priors(ws_b2, sc["priors"], base_dir=loc_b2)
        profile_workspace(ws_b2, base_dir=loc_b2, use_priors=True, enable_diagnostics=True)
        yaml_b2 = tmp_root / f"{ws_b2}.yaml"
        scaffold_ontology(ws_b2, yaml_b2, base_dir=loc_b2)
        b2_ms = (time.perf_counter() - t0_b2) * 1000.0

        with closing(connect_readonly(ws_b2, base_dir=loc_b2, allow_internal_tables=True)) as conn:
            b2_selected = {
                (r["source_table"], r["source_column"], r["target_table"], r["target_column"])
                for r in conn.execute("SELECT * FROM _catalog_fk_decisions WHERE decision = 'selected'")
            }
            b2_repaired = {
                (r["source_table"], r["source_column"], r["target_table"], r["target_column"])
                for r in conn.execute("SELECT * FROM _catalog_fk_decisions WHERE decision = 'needs_repair'")
            }
        b2_full_edges = b2_selected | b2_repaired

        b2_defs: dict[tuple[str, str], str] = {}
        doc_b2 = miniyaml.safe_load(yaml_b2.read_text(encoding="utf-8"))
        for r in doc_b2.get("relationships", []):
            if r.get("is_default"):
                b2_defs[(r["source_table"], r["target_table"])] = r["source_column"]

        # Scenario scoring
        row_entry: dict[str, Any] = {
            "id": sid,
            "name": sc["name"],
            "gold_clean": len(gold_clean),
            "gold_repair": len(gold_repair),
            "methods": {},
        }

        method_preds = {
            "B0": (b0_edges, b0_defs, gold_all, b0_ms),
            "B1": (b1_edges, b1_defs, gold_all, b1_ms),
            "B2_strict": (b2_selected, b2_defs, gold_clean if gold_clean else gold_all, b2_ms),
            "B2_full": (b2_full_edges, b2_defs, gold_all, b2_ms),
        }
        for mname, (pred, defs, target_gold, ms_val) in method_preds.items():
            # For overall benchmark fairness, score B0/B1/B2_strict/B2_full also consistently against gold_all
            tp = len(pred & gold_all)
            fp = len(pred - gold_all)
            fn = len(gold_all - pred)
            p_all, r_all, f1_all = _precision_recall_f1(pred, gold_all)
            agg[mname]["tp"] += tp
            agg[mname]["fp"] += fp
            agg[mname]["fn"] += fn
            agg[mname]["ms"] += ms_val

            if gold_defaults:
                agg[mname]["rp_tot"] += len(gold_defaults)
                agg[mname]["rp_hit"] += sum(1 for k, v in gold_defaults.items() if defs.get(k) == v)
            if gold_repair:
                agg[mname]["rep_tot"] += len(gold_repair)
                agg[mname]["rep_hit"] += len(pred & gold_repair)
            if gold_rejects:
                agg[mname]["rej_tot"] += len(gold_rejects)
                agg[mname]["rej_hit"] += len(gold_rejects - pred)

            row_entry["methods"][mname] = {
                "precision": p_all,
                "recall": r_all,
                "f1": f1_all,
                "pred_count": len(pred),
                "tp": tp,
                "fp": fp,
                "ms": round(ms_val, 1),
            }

        per_scenario.append(row_entry)

    overall: dict[str, Any] = {}
    for m in methods:
        d = agg[m]
        tp, fp, fn = d["tp"], d["fp"], d["fn"]
        prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        overall[m] = {
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
            "tp": int(tp),
            "fp": int(fp),
            "fn": int(fn),
            "role_playing_top1": round(d["rp_hit"] / d["rp_tot"], 4) if d["rp_tot"] > 0 else None,
            "broken_join_recovery": round(d["rep_hit"] / d["rep_tot"], 4) if d["rep_tot"] > 0 else None,
            "false_positive_rejection": round(d["rej_hit"] / d["rej_tot"], 4) if d["rej_tot"] > 0 else None,
            "total_ms": round(d["ms"], 1),
        }

    return {"scenarios": per_scenario, "overall": overall}


def _run_external_sqlite_dir(ext_dir: Path, tmp_root: Path) -> list[dict[str, Any]]:
    """Run live v0.2 vs v0.3 comparison on external SQLite DBs (e.g. BIRD Mini-Dev / Spider 2.0-Lite)."""
    dbs = sorted([*ext_dir.rglob("*.sqlite"), *ext_dir.rglob("*.sqlite3"), *ext_dir.rglob("*.db")])
    results: list[dict[str, Any]] = []
    for db_path in dbs:
        gold: set[Edge] = set()
        # Strip explicit FK constraints into a clone DB so ontology-engine discovers them cold
        clone_db = tmp_root / "ext_clones" / db_path.name
        clone_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db_path)) as src_conn, closing(sqlite3.connect(clone_db)) as dst_conn:
            tbls = [
                r[0]
                for r in src_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for tbl in tbls:
                qt = quote_ident(tbl)
                for fk in src_conn.execute(f"PRAGMA foreign_key_list({qt})").fetchall():
                    gold.add((tbl.lower(), str(fk[3]).lower(), str(fk[2]).lower(), str(fk[4]).lower()))
                cols_info = src_conn.execute(f"PRAGMA table_info({qt})").fetchall()
                col_defs = ", ".join(f"{quote_ident(c[1])} {c[2] or 'TEXT'}" for c in cols_info)
                dst_conn.execute(f"CREATE TABLE {qt} ({col_defs})")
                rows = src_conn.execute(f"SELECT * FROM {qt}").fetchall()
                if rows:
                    ph = ", ".join(["?"] * len(cols_info))
                    dst_conn.executemany(f"INSERT INTO {qt} VALUES ({ph})", rows)
            dst_conn.commit()

        if not gold:
            continue

        ws = f"ext_{db_path.stem}"
        loc_v2 = tmp_root / f"{ws}_v2"
        loc_v3 = tmp_root / f"{ws}_v3"
        ingest_source(ws, clone_db, base_dir=loc_v2)
        profile_workspace(ws, base_dir=loc_v2, use_priors=False, enable_diagnostics=False)
        with closing(connect_readonly(ws, base_dir=loc_v2, allow_internal_tables=True)) as c2:
            p2 = {(r["source_table"], r["source_column"], r["target_table"], r["target_column"]) for r in c2.execute("SELECT * FROM _catalog_fk_candidates")}

        ingest_source(ws, clone_db, base_dir=loc_v3)
        # Ingest sibling metadata SQL/CSV/JSON if present
        for cand in db_path.parent.iterdir():
            if cand.is_file() and cand.suffix.lower() in {".sql", ".csv", ".json"}:
                try:
                    ingest_priors(ws, cand, base_dir=loc_v3)
                except Exception:
                    pass
        profile_workspace(ws, base_dir=loc_v3, use_priors=True, enable_diagnostics=True)
        with closing(connect_readonly(ws, base_dir=loc_v3, allow_internal_tables=True)) as c3:
            p3 = {(r["source_table"], r["source_column"], r["target_table"], r["target_column"]) for r in c3.execute("SELECT * FROM _catalog_fk_decisions WHERE decision IN ('selected', 'needs_repair')")}

        results.append(
            {
                "db": db_path.name,
                "gold_fks": len(gold),
                "v02_prf": _precision_recall_f1(p2, gold),
                "v03_prf": _precision_recall_f1(p3, gold),
            }
        )
    return results


def _build_showcase_xai(tmp_root: Path, out_html: Path) -> dict[str, Any]:
    """Create a realistic enterprise showcase workspace and export standalone xAI HTML."""
    sc_root = tmp_root / "enterprise_xai_showcase"
    src_db = sc_root / "src" / "erp.sqlite"
    priors_dir = sc_root / "priors"
    loc_dir = sc_root / "local"
    src_db.parent.mkdir(parents=True, exist_ok=True)
    priors_dir.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(src_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE employees (emp_id INTEGER PRIMARY KEY, full_name TEXT);
            CREATE TABLE customers (cust_key INTEGER PRIMARY KEY, segment TEXT);
            CREATE TABLE old_customers (cust_key INTEGER PRIMARY KEY, segment TEXT);
            CREATE TABLE branches (branch_id INTEGER PRIMARY KEY, branch_code TEXT, bname TEXT);
            CREATE TABLE channels (id INTEGER PRIMARY KEY, ch_name TEXT);
            CREATE TABLE incidents (id INTEGER PRIMARY KEY, title TEXT);
            CREATE TABLE invoices (branch_id INTEGER, inv_no INTEGER, inv_total REAL);
            CREATE TABLE orders (
                order_id INTEGER PRIMARY KEY,
                cst_no INTEGER,
                sales_emp_id INTEGER,
                approver_emp_id INTEGER,
                priority_tier INTEGER,
                amt REAL
            );
            CREATE TABLE orders_z (order_id INTEGER PRIMARY KEY, customer_id TEXT, amt REAL);
            CREATE TABLE tickets (ticket_id INTEGER PRIMARY KEY, incident_id TEXT, priority_tier INTEGER);
            CREATE TABLE invoice_lines (line_id INTEGER PRIMARY KEY, branch_id INTEGER, inv_no INTEGER, line_amt REAL);
            """
        )
        conn.executemany("INSERT INTO employees VALUES (?, ?)", [(i, f"Rep{i}") for i in range(1, 7)])
        conn.executemany("INSERT INTO customers VALUES (?, ?)", [(100 + i, f"Seg{i%3}") for i in range(1, 11)])
        conn.executemany("INSERT INTO old_customers VALUES (?, ?)", [(100 + i, f"Seg{i%3}") for i in range(1, 11)])
        conn.executemany("INSERT INTO branches VALUES (?, ?, ?)", [(b, f"BR0{b}", f"Branch{b}") for b in (1, 2, 3)])
        conn.executemany("INSERT INTO channels VALUES (?, ?)", [(1, "Web"), (2, "Mobile"), (3, "Store")])
        conn.executemany("INSERT INTO incidents VALUES (?, ?)", [(40 + i, f"Inc{i}") for i in range(1, 6)])
        conn.executemany("INSERT INTO invoices VALUES (?, ?, ?)", [(b, inv, 100.0 * inv) for b in (1, 2, 3) for inv in (1001, 1002, 1003)])
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)",
            [
                (oid, 100 + ((oid - 1) % 10) + 1 if oid <= 16 else 900 + oid, ((oid - 1) % 6) + 1, ((oid) % 6) + 1, ((oid - 1) % 3) + 1, 55.0 * oid)
                for oid in range(1, 21)
            ],
        )
        conn.executemany(
            "INSERT INTO orders_z VALUES (?, ?, ?)",
            [(i, f"00{100 + ((i - 1) % 10) + 1}", 19.5 * i) for i in range(1, 11)],
        )
        conn.executemany(
            "INSERT INTO tickets VALUES (?, ?, ?)",
            [(i, f"INC-00{40 + ((i - 1) % 5) + 1}", ((i - 1) % 3) + 1) for i in range(1, 11)],
        )
        lid = 1
        for b in (1, 2, 3):
            for inv in (1001, 1002, 1003):
                conn.execute("INSERT INTO invoice_lines VALUES (?, ?, ?, ?)", (lid, b, inv, 50.0))
                lid += 1
        conn.commit()

    _write_csv(
        priors_dir / "dict.csv",
        ["table_name", "column_name", "description", "is_primary_key", "fk_target_table", "fk_target_column"],
        [
            ["customers", "cust_key", "Enterprise customer surrogate key", "1", "", ""],
            ["orders", "cst_no", "Legacy customer FK alias", "0", "customers", "cust_key"],
            ["orders_z", "customer_id", "Zero-padded customer reference", "0", "customers", "cust_key"],
        ],
    )
    (priors_dir / "enterprise.sql").write_text(
        """
        ALTER TABLE orders ADD CONSTRAINT fk_ord_sales FOREIGN KEY (sales_emp_id) REFERENCES employees(emp_id);
        ALTER TABLE orders ADD CONSTRAINT fk_ord_appr FOREIGN KEY (approver_emp_id) REFERENCES employees(emp_id);
        ALTER TABLE tickets ADD CONSTRAINT fk_tkt_inc FOREIGN KEY (incident_id) REFERENCES incidents(id);
        ALTER TABLE invoices ADD CONSTRAINT fk_inv_br FOREIGN KEY (branch_id) REFERENCES branches(branch_id);
        GO
        CREATE VIEW v_sales_1 AS SELECT o.order_id FROM orders o JOIN employees e ON o.sales_emp_id = e.emp_id;
        GO
        CREATE VIEW v_sales_2 AS SELECT o.order_id FROM employees e JOIN orders o ON e.emp_id = o.sales_emp_id;
        GO
        CREATE VIEW v_sales_3 AS SELECT o.order_id FROM orders o JOIN employees e ON o.sales_emp_id = e.emp_id;
        GO
        CREATE VIEW v_audit_appr AS SELECT o.order_id FROM orders o JOIN employees e ON o.approver_emp_id = e.emp_id;
        GO
        CREATE VIEW v_inv_fanout AS SELECT il.line_id FROM invoice_lines il JOIN invoices i ON il.inv_no = i.inv_no;
        """,
        encoding="utf-8",
    )

    ingest_source("enterprise_v3", src_db, base_dir=loc_dir)
    ingest_priors("enterprise_v3", priors_dir, base_dir=loc_dir)
    profile_workspace("enterprise_v3", base_dir=loc_dir, use_priors=True, enable_diagnostics=True)
    yaml_p = sc_root / "enterprise_v3.yaml"
    scaffold_ontology("enterprise_v3", yaml_p, base_dir=loc_dir)
    compile_ontology("enterprise_v3", yaml_p, base_dir=loc_dir)
    return export_xai_html("enterprise_v3", out_html, base_dir=loc_dir)


def _render_benchmark_html(summary: dict[str, Any], out_path: Path) -> None:
    overall = summary["overall"]
    scenarios = summary["scenarios"]
    ext = summary.get("external_results") or []

    def pct(v: float | None) -> str:
        return "n/a" if v is None else f"{v * 100:.1f}%"

    bar_rows = [
        ("B0 Naive Overlap", overall["B0"]["f1"], "--ds-status-warning-bg"),
        ("B1 v0.2.0 Baseline", overall["B1"]["f1"], "--ds-chart-sister"),
        ("B2 v0.3.0 Strict (Selected)", overall["B2_strict"]["f1"], "--ds-chart-categorical-1"),
        ("B2 v0.3.0 Full (Selected + Repaired)", overall["B2_full"]["f1"], "--ds-status-normal-bg"),
    ]
    svg_bars: list[str] = []
    for idx, (label, val, token) in enumerate(bar_rows):
        y = 20 + idx * 44
        w = max(8, int(round(val * 380)))
        svg_bars.append(
            f'<text x="0" y="{y + 18}" fill="var(--ds-text-primary)" font-size="14" font-weight="600">{html_lib.escape(label)}</text>'
            f'<rect x="275" y="{y + 4}" width="380" height="20" rx="4" fill="var(--ds-surface-inset)" />'
            f'<rect x="275" y="{y + 4}" width="{w}" height="20" rx="4" fill="var({token})" />'
            f'<text x="665" y="{y + 19}" fill="var(--ds-text-primary)" font-size="14" font-weight="600">{val * 100:.1f}% F1</text>'
        )

    sc_rows_html: list[str] = []
    for sc in scenarios:
        m = sc["methods"]
        sc_rows_html.append(
            f"<tr>"
            f"<td><strong>{html_lib.escape(sc['id'])}</strong>: {html_lib.escape(sc['name'])}</td>"
            f"<td class=\"ds-num\">{sc['gold_clean']} / {sc['gold_repair']}</td>"
            f"<td class=\"ds-num\">{pct(m['B0']['f1'])} (FP={m['B0']['fp']})</td>"
            f"<td class=\"ds-num\">{pct(m['B1']['f1'])} (FP={m['B1']['fp']})</td>"
            f"<td class=\"ds-num\">{pct(m['B2_strict']['f1'])} (FP={m['B2_strict']['fp']})</td>"
            f"<td class=\"ds-num\"><strong>{pct(m['B2_full']['f1'])}</strong> (FP={m['B2_full']['fp']})</td>"
            f"<td class=\"ds-num\">{m['B2_full']['ms']:.1f} ms</td>"
            f"</tr>"
        )

    ext_section = ""
    if ext:
        erows = "".join(
            f"<tr><td>{html_lib.escape(r['db'])}</td><td class='ds-num'>{r['gold_fks']}</td>"
            f"<td class='ds-num'>{pct(r['v02_prf'][2])}</td><td class='ds-num'>{pct(r['v03_prf'][2])}</td></tr>"
            for r in ext
        )
        ext_section = (
            f"<section class='ds-card' style='margin-top:var(--ds-space-4);'>"
            f"<h3>External SQLite Corpus Results</h3>"
            f"<table><thead><tr><th>Database</th><th>Gold FKs</th><th>v0.2 F1</th><th>v0.3 F1</th></tr></thead>"
            f"<tbody>{erows}</tbody></table></section>"
        )

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ontology-engine v0.3.0 Benchmark & Ablation Report</title>
  <style id="ds-tokens">
{DESIGN_SYSTEM_TOKENS_CSS}
  </style>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: var(--ds-space-6);
      background: var(--ds-surface-canvas);
      color: var(--ds-text-primary);
      font-family: var(--ds-font-family-sans);
      font-size: var(--ds-type-body);
      line-height: var(--ds-font-lineHeight);
    }}
    .wrap {{ max-width: 1180px; margin: 0 auto; }}
    header {{
      display: flex; flex-wrap: wrap; justify-content: space-between; gap: var(--ds-space-4);
      padding-bottom: var(--ds-space-4); border-bottom: 1px solid var(--ds-border-default); margin-bottom: var(--ds-space-6);
    }}
    h1 {{ margin: 0 0 var(--ds-space-1); font-size: var(--ds-type-heading); }}
    h2 {{ margin: 0 0 var(--ds-space-3); font-size: var(--ds-type-title); }}
    .sub {{ color: var(--ds-text-secondary); margin: 0; font-size: var(--ds-type-body); }}
    .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: var(--ds-space-4); margin-bottom: var(--ds-space-6); }}
    .k-lbl {{ color: var(--ds-text-secondary); font-size: var(--ds-type-small); font-weight: 600; }}
    .grid-2 {{ display: grid; grid-template-columns: 1fr; gap: var(--ds-space-4); margin-bottom: var(--ds-space-6); }}
    table {{ width: 100%; border-collapse: collapse; margin-top: var(--ds-space-3); font-size: var(--ds-type-small); }}
    th, td {{ text-align: left; padding: var(--ds-space-2) var(--ds-space-3); border-bottom: 1px solid var(--ds-border-default); }}
    th {{ background: var(--ds-surface-inset); font-weight: 600; }}
    .btn {{
      padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius-control);
      border: 1px solid var(--ds-border-default); background: var(--ds-surface-raised);
      color: var(--ds-text-primary); font-size: var(--ds-type-small); font-weight: 600; cursor: pointer;
    }}
    code {{ font-family: var(--ds-font-family-mono); font-size: var(--ds-type-small); background: var(--ds-surface-inset); padding: 2px 6px; border-radius: var(--ds-radius-control); }}
  </style>
</head>
<body class="ds-scope">
  <main class="wrap">
    <header>
      <div>
        <h1>ontology-engine v0.3.0 Live Benchmark & Ablation Report</h1>
        <p class="sub">Measured live on isolated SQLite databases (B0 Naive Overlap vs. B1 v0.2.0 vs. B2 v0.3.0) | Generated {html_lib.escape(summary['generated_at'])}</p>
      </div>
      <div>
        <button class="btn" type="button" onclick="document.documentElement.setAttribute('data-theme', document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark')">Toggle Theme</button>
      </div>
    </header>

    <section class="kpis" aria-label="Headline ablation results">
      <article class="ds-card ds-card--normal">
        <div class="k-lbl">B2 v0.3.0 Full F1 (Selected + Repaired)</div>
        <div class="ds-kpi">{pct(overall['B2_full']['f1'])}</div>
        <div class="k-lbl">B1 v0.2.0: {pct(overall['B1']['f1'])} | B0 Naive: {pct(overall['B0']['f1'])}</div>
      </article>
      <article class="ds-card ds-card--watch">
        <div class="k-lbl">B2 Strict Selected Precision</div>
        <div class="ds-kpi">{pct(overall['B2_strict']['precision'])}</div>
        <div class="k-lbl">False Positives: {overall['B2_strict']['fp']} (B0: {overall['B0']['fp']})</div>
      </article>
      <article class="ds-card ds-card--normal">
        <div class="k-lbl">Role-Playing Top-1 (SQL Views)</div>
        <div class="ds-kpi">{pct(overall['B2_full']['role_playing_top1'])}</div>
        <div class="k-lbl">B1 v0.2.0: {pct(overall['B1']['role_playing_top1'])}</div>
      </article>
      <article class="ds-card ds-card--normal">
        <div class="k-lbl">Broken-Join Recovery (T1..T5)</div>
        <div class="ds-kpi">{pct(overall['B2_full']['broken_join_recovery'])}</div>
        <div class="k-lbl">False-Positive Rejection: {pct(overall['B2_full']['false_positive_rejection'])}</div>
      </article>
    </section>

    <section class="grid-2">
      <article class="ds-card">
        <h2>Aggregate F1 Comparison Across All 6 Scenarios</h2>
        <svg viewBox="0 0 760 190" role="img" aria-label="Aggregate F1 bar chart comparing B0, B1, B2 Strict, and B2 Full" style="width:100%; max-width:760px; height:auto;">
          {''.join(svg_bars)}
        </svg>
      </article>

      <article class="ds-card">
        <h2>Method Ablation Summary</h2>
        <table>
          <thead>
            <tr>
              <th>Method</th>
              <th>Precision</th>
              <th>Recall</th>
              <th>F1</th>
              <th>TP / FP / FN</th>
              <th>Role-Playing Top-1</th>
              <th>Broken-Join Recovery</th>
              <th>FP Rejection</th>
              <th>Elapsed</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td><strong>B0: Naive Value Overlap (&ge;80%)</strong></td>
              <td class="ds-num">{pct(overall['B0']['precision'])}</td>
              <td class="ds-num">{pct(overall['B0']['recall'])}</td>
              <td class="ds-num">{pct(overall['B0']['f1'])}</td>
              <td class="ds-num">{overall['B0']['tp']} / {overall['B0']['fp']} / {overall['B0']['fn']}</td>
              <td class="ds-num">{pct(overall['B0']['role_playing_top1'])}</td>
              <td class="ds-num">{pct(overall['B0']['broken_join_recovery'])}</td>
              <td class="ds-num">{pct(overall['B0']['false_positive_rejection'])}</td>
              <td class="ds-num">{overall['B0']['total_ms']:.1f} ms</td>
            </tr>
            <tr>
              <td><strong>B1: ontology-engine v0.2.0 (No Priors / No xAI)</strong></td>
              <td class="ds-num">{pct(overall['B1']['precision'])}</td>
              <td class="ds-num">{pct(overall['B1']['recall'])}</td>
              <td class="ds-num">{pct(overall['B1']['f1'])}</td>
              <td class="ds-num">{overall['B1']['tp']} / {overall['B1']['fp']} / {overall['B1']['fn']}</td>
              <td class="ds-num">{pct(overall['B1']['role_playing_top1'])}</td>
              <td class="ds-num">{pct(overall['B1']['broken_join_recovery'])}</td>
              <td class="ds-num">{pct(overall['B1']['false_positive_rejection'])}</td>
              <td class="ds-num">{overall['B1']['total_ms']:.1f} ms</td>
            </tr>
            <tr>
              <td><strong>B2-Strict: v0.3.0 (<code>selected</code> edges only)</strong></td>
              <td class="ds-num">{pct(overall['B2_strict']['precision'])}</td>
              <td class="ds-num">{pct(overall['B2_strict']['recall'])}</td>
              <td class="ds-num">{pct(overall['B2_strict']['f1'])}</td>
              <td class="ds-num">{overall['B2_strict']['tp']} / {overall['B2_strict']['fp']} / {overall['B2_strict']['fn']}</td>
              <td class="ds-num">{pct(overall['B2_strict']['role_playing_top1'])}</td>
              <td class="ds-num">{pct(overall['B2_strict']['broken_join_recovery'])}</td>
              <td class="ds-num">{pct(overall['B2_strict']['false_positive_rejection'])}</td>
              <td class="ds-num">{overall['B2_strict']['total_ms']:.1f} ms</td>
            </tr>
            <tr>
              <td><strong>B2-Full: v0.3.0 (<code>selected</code> + <code>needs_repair</code>)</strong></td>
              <td class="ds-num">{pct(overall['B2_full']['precision'])}</td>
              <td class="ds-num">{pct(overall['B2_full']['recall'])}</td>
              <td class="ds-num">{pct(overall['B2_full']['f1'])}</td>
              <td class="ds-num">{overall['B2_full']['tp']} / {overall['B2_full']['fp']} / {overall['B2_full']['fn']}</td>
              <td class="ds-num">{pct(overall['B2_full']['role_playing_top1'])}</td>
              <td class="ds-num">{pct(overall['B2_full']['broken_join_recovery'])}</td>
              <td class="ds-num">{pct(overall['B2_full']['false_positive_rejection'])}</td>
              <td class="ds-num">{overall['B2_full']['total_ms']:.1f} ms</td>
            </tr>
          </tbody>
        </table>
      </article>

      <article class="ds-card">
        <h2>Scenario-by-Scenario Breakdown</h2>
        <table>
          <thead>
            <tr>
              <th>Scenario</th>
              <th>Gold (Clean / Repair)</th>
              <th>B0 F1</th>
              <th>B1 v0.2 F1</th>
              <th>B2-Strict F1</th>
              <th>B2-Full F1</th>
              <th>v0.3 Latency</th>
            </tr>
          </thead>
          <tbody>
            {''.join(sc_rows_html)}
          </tbody>
        </table>
      </article>

      {ext_section}

      <article class="ds-card ds-card--watch">
        <h3>Scope & External Corpus Note</h3>
        <p style="margin:0;">Tier 1 (S1..S6) results above were measured live by building and profiling isolated SQLite databases in <code>.local/benchmark-tmp/</code>. To measure external SQLite corpora such as BIRD Mini-Dev or Spider 2.0-Lite offline, pass <code>--external-sqlite-dir &lt;dir&gt;</code>; the adapter strips existing <code>FOREIGN KEY</code> DDL from copies, runs <code>v0.2</code> vs. <code>v0.3</code>, and scores against <code>PRAGMA foreign_key_list</code>.</p>
      </article>
    </section>
  </main>
</body>
</html>
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live v0.3.0 benchmark and ablation runner.")
    parser.add_argument("--external-sqlite-dir", default=None, help="Optional directory containing external SQLite DBs.")
    parser.add_argument("--benchmark-html", default=str(REPO_ROOT / "dist" / "benchmark-v0.3.0.html"))
    parser.add_argument("--sample-xai-html", default=str(REPO_ROOT / "dist" / "sample-xai-v0.3.0.html"))
    parser.add_argument("--summary-json", default=str(REPO_ROOT / ".local" / "v030_benchmark_summary.json"))
    parser.add_argument("--keep-tmp", action="store_true")
    args = parser.parse_args(argv)

    tmp_root = REPO_ROOT / ".local" / "benchmark-tmp"
    if tmp_root.exists():
        shutil.rmtree(tmp_root)
    tmp_root.mkdir(parents=True, exist_ok=True)

    try:
        internal = _run_internal_benchmark(tmp_root)
        external_results: list[dict[str, Any]] = []
        if args.external_sqlite_dir:
            ext_p = Path(args.external_sqlite_dir)
            if not ext_p.is_dir():
                raise FileNotFoundError(f"External SQLite directory not found: {ext_p}")
            external_results = _run_external_sqlite_dir(ext_p, tmp_root)

        summary = {
            "ok": True,
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "scenarios": internal["scenarios"],
            "overall": internal["overall"],
            "external_results": external_results,
        }

        sum_path = Path(args.summary_json)
        sum_path.parent.mkdir(parents=True, exist_ok=True)
        sum_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

        bench_html_path = Path(args.benchmark_html)
        _render_benchmark_html(summary, bench_html_path)

        xai_html_path = Path(args.sample_xai_html)
        xai_res = _build_showcase_xai(tmp_root, xai_html_path)

        print(json.dumps({"ok": True, "overall": summary["overall"], "xai_summary": xai_res["summary"], "benchmark_html": str(bench_html_path), "sample_xai_html": str(xai_html_path)}, indent=2))
        return 0
    finally:
        if not args.keep_tmp and tmp_root.exists():
            shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
