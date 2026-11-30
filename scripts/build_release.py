"""Zero-dependency release builder: compiles `dist/ontology-engine.pyz`, runs `python -I` smoke test, and builds `dist/ontology-engine-v0.3.0.zip`."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile
import zipapp

REPO_ROOT = Path(__file__).resolve().parents[1]
DIST_DIR = REPO_ROOT / "dist"
PYZ_PATH = DIST_DIR / "ontology-engine.pyz"
ZIP_PATH = DIST_DIR / "ontology-engine-v0.3.0.zip"
ARCHIVE_PREFIX = "ontology-engine-v0.3.0"

EXACT_FILES = [
    "pyproject.toml",
    ".gitignore",
    "README.md",
    "HOW-TO-INSTALL.md",
    "HOW-TO-INSTALL.html",
    "AGENTS.md",
    "docs/BENCHMARK_RESULTS_V03.html",
    "docs/CONCEPT_OVERVIEW.html",
    "docs/DATA_EXTRACTION_GUIDE.md",
    "docs/IMPLEMENTATION_SPEC.md",
    "docs/IMPLEMENTATION_SPEC.html",
    "docs/PACKAGE_SECURITY_REPORT.md",
    "docs/PLAN_V03.html",
    "docs/PURE_PYTHON_V02_BLUEPRINT.md",
    "docs/SAMPLE_XAI_REPORT.html",
    "docs/SQL_AND_DB_ONBOARDING_TEMPLATE.md",
    "docs/sql/sqlserver_readonly_extract_kit.sql",
    "skills/ontology-builder/SKILL.md",
    "skills/ontology-analyst/SKILL.md",
    "scripts/benchmark_v03.py",
    "scripts/build_release.py",
]

FORBIDDEN_NAME_PARTS = (".git/", "/.git", ".local", "__pycache__", ".pyc", ".pytest_cache", "plan.md", "dist/", "c15" + "51")
FORBIDDEN_CONTENT_NEEDLES = (b"_" + b"para", b"users" + b"/pc", b"users" + b"\\pc", b"c15" + b"51")


def build_pyz() -> dict[str, object]:
    stage_dir = REPO_ROOT / ".local" / "pyz_stage"
    shutil.rmtree(stage_dir, ignore_errors=True)
    try:
        pkg_dst = stage_dir / "ontology_engine"
        pkg_dst.mkdir(parents=True, exist_ok=True)
        for py_file in sorted((REPO_ROOT / "src" / "ontology_engine").glob("*.py")):
            shutil.copy2(py_file, pkg_dst / py_file.name)

        DIST_DIR.mkdir(parents=True, exist_ok=True)
        zipapp.create_archive(
            source=stage_dir,
            target=PYZ_PATH,
            interpreter="/usr/bin/env python3",
            main="ontology_engine.cli:main",
            compressed=True,
        )
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

    pyz_bytes = PYZ_PATH.read_bytes()
    return {
        "pyz_path": str(PYZ_PATH),
        "pyz_bytes": len(pyz_bytes),
        "pyz_sha256": hashlib.sha256(pyz_bytes).hexdigest(),
    }


def run_isolated_pyz_smoke() -> dict[str, object]:
    smoke_dir = REPO_ROOT / ".local" / "pyz_smoke_tmp"
    shutil.rmtree(smoke_dir, ignore_errors=True)
    try:
        local_dir = smoke_dir / "local"
        src_dir = smoke_dir / "sources"
        priors_dir = smoke_dir / "priors"
        local_dir.mkdir(parents=True, exist_ok=True)
        src_dir.mkdir(parents=True, exist_ok=True)
        priors_dir.mkdir(parents=True, exist_ok=True)

        (src_dir / "customers.csv").write_text("id,name\n1,Alice\n2,Bob\n", encoding="utf-8")
        (src_dir / "orders.csv").write_text(
            "order_id,customer_id,status,amount\n10,1,Open,120.5\n11,2,Closed,80.0\n",
            encoding="utf-8",
        )
        (priors_dir / "ddl.sql").write_text(
            "ALTER TABLE orders ADD CONSTRAINT fk_o_c FOREIGN KEY (customer_id) REFERENCES customers(id);",
            encoding="utf-8",
        )
        yaml_path = smoke_dir / "ontology.yaml"

        def run_cli(*args: str) -> dict[str, object]:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(PYZ_PATH), "--local-dir", str(local_dir), *args],
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(proc.stdout)

        ing = run_cli("ingest", "smoke", str(src_dir))
        pri = run_cli("ingest-priors", "smoke", str(priors_dir))
        prof = run_cli("profile", "smoke")
        expl = run_cli("explain", "smoke")
        scaf = run_cli("scaffold", "smoke", str(yaml_path))
        comp = run_cli("compile", "smoke", str(yaml_path))
        srch = run_cli("search", "smoke", "orders")
        sql_res = run_cli("sql", "smoke", "SELECT SUM(amount) AS total FROM orders WHERE status = 'Open'")

        # Test serve-mcp JSON-RPC 2.0 handshake in isolated mode
        frames = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_workspaces", "arguments": {}}}),
            ]
        ) + "\n"
        mcp_proc = subprocess.run(
            [sys.executable, "-I", "-B", str(PYZ_PATH), "--local-dir", str(local_dir), "serve-mcp"],
            input=frames,
            capture_output=True,
            text=True,
            check=True,
        )
        mcp_resps = [json.loads(line) for line in mcp_proc.stdout.splitlines() if line.strip()]
        return {
            "ok": True,
            "isolated_mode": True,
            "ingested_sources": len(ing["sources"]),
            "prior_relationships": pri["prior_relationships"],
            "tables_profiled": prof["tables_profiled"],
            "fk_candidates": len(prof["fk_candidates"]),
            "explain_ok": expl["ok"],
            "compiled_terms": comp["terms"],
            "search_hits": len(srch["results"]),
            "sql_total": sql_res["rows"][0]["total"],
            "mcp_tool_count": len(mcp_resps[1]["result"]["tools"]),
            "mcp_workspaces_ok": mcp_resps[2]["result"]["structuredContent"]["ok"],
        }
    finally:
        shutil.rmtree(smoke_dir, ignore_errors=True)


def build_and_audit_release_zip() -> dict[str, object]:
    rel_paths: list[str] = list(EXACT_FILES)
    for p in sorted((REPO_ROOT / "src" / "ontology_engine").glob("*.py")):
        rel_paths.append(p.relative_to(REPO_ROOT).as_posix())
    for p in sorted((REPO_ROOT / "tests").glob("*.py")):
        rel_paths.append(p.relative_to(REPO_ROOT).as_posix())
    rel_paths = sorted(set(rel_paths))

    for rel in rel_paths:
        assert (REPO_ROOT / rel).is_file(), f"Missing file: {rel}"

    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel in rel_paths:
            zf.write(REPO_ROOT / rel, arcname=f"{ARCHIVE_PREFIX}/{rel}")
        zf.write(PYZ_PATH, arcname=f"{ARCHIVE_PREFIX}/bin/ontology-engine.pyz")

    manifest: list[dict[str, object]] = []
    uncompressed_total = 0
    bad_names: list[str] = []
    leaks: list[dict[str, str]] = []

    with zipfile.ZipFile(ZIP_PATH, "r") as zf:
        bad_crc = zf.testzip()
        assert bad_crc is None, f"Corrupt zip entry: {bad_crc}"
        for info in zf.infolist():
            low_name = info.filename.lower()
            if any(part in low_name for part in FORBIDDEN_NAME_PARTS) and not low_name.endswith("/.gitignore"):
                bad_names.append(info.filename)
            raw = zf.read(info.filename)
            if info.filename.endswith(".pyz"):
                with zipfile.ZipFile(io.BytesIO(raw), "r") as pyz_zf:
                    for p_info in pyz_zf.infolist():
                        p_low = pyz_zf.read(p_info.filename).lower()
                        for needle in FORBIDDEN_CONTENT_NEEDLES:
                            if needle in p_low:
                                leaks.append({"file": f"{info.filename}:{p_info.filename}", "needle": needle.decode("ascii")})
            else:
                low_raw = raw.lower()
                for needle in FORBIDDEN_CONTENT_NEEDLES:
                    if needle in low_raw:
                        leaks.append({"file": info.filename, "needle": needle.decode("ascii")})
            uncompressed_total += info.file_size
            manifest.append(
                {
                    "path": info.filename,
                    "size_bytes": info.file_size,
                    "compressed_bytes": info.compress_size,
                }
            )

    assert not bad_names, f"Forbidden entries in zip: {bad_names}"
    assert not leaks, f"Privacy/path leaks in zip: {leaks}"

    zip_bytes = ZIP_PATH.read_bytes()
    return {
        "zip_path": str(ZIP_PATH),
        "file_count": len(manifest),
        "uncompressed_bytes": uncompressed_total,
        "compressed_bytes": len(zip_bytes),
        "zip_sha256": hashlib.sha256(zip_bytes).hexdigest(),
        "privacy_scrub_passed": True,
        "manifest": manifest,
    }


def main() -> int:
    pyz_info = build_pyz()
    smoke_info = run_isolated_pyz_smoke()
    zip_info = build_and_audit_release_zip()
    summary = {
        "ok": True,
        "pyz": pyz_info,
        "isolated_smoke": smoke_info,
        "zip": {k: v for k, v in zip_info.items() if k != "manifest"},
        "manifest": zip_info["manifest"],
    }
    print(json.dumps({k: v for k, v in summary.items() if k != "manifest"}, indent=2))
    manifest_out = REPO_ROOT / ".local" / "v030_release_summary.json"
    manifest_out.parent.mkdir(parents=True, exist_ok=True)
    manifest_out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
