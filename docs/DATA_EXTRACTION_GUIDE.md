# SQL Server Safe Read-Only Data Extraction Guide (`ontology-engine` v0.3.0)

This playbook helps engineers and analysts extract schema metadata, historical SQL view/procedure logic, and referentially intact sample datasets from Microsoft SQL Server **without locking production tables or connecting `ontology-engine` directly to production databases**.

---

## 1. Golden Safety Rules Before Running Any Extract

1. **Prefer a Read-Only Replica or Snapshot:** Run extraction queries against a read-only secondary replica or nightly reporting mirror whenever available.
2. **Protect Production Sessions (Never `NOLOCK` Dirty Reads Unless Explicit):** Start your extraction session with bounded lock timeouts and read-committed isolation (Read Committed Snapshot Isolation / RCSI if enabled on your database):
   ```sql
   SET TRANSACTION ISOLATION LEVEL READ COMMITTED;
   SET LOCK_TIMEOUT 5000; -- Abort wait cleanly after 5 seconds instead of queuing behind writes
   ```
3. **Mask PII at Extraction Time (`HASHBYTES`):** Never export raw personal identifiers (national IDs, emails, phone numbers, card numbers) into offline sample folders. Hash or mask sensitive columns directly inside your `SELECT`:
   ```sql
   CONVERT(VARCHAR(64), HASHBYTES('SHA2_256', CONCAT('salt_', CAST(customer_email AS NVARCHAR(256)))), 2) AS customer_email_hash
   ```
4. **Preserve Leading Zeros (`'007'`) and Multi-Line Strings:**
   - **SSMS (SQL Server Management Studio):** Use *Results to File* or *Export Data Wizard* with **UTF-8 (`65001`)** encoding, double-quote text qualifiers (`"`), and comma or tab delimiters. **Never** open raw CSV exports directly in Excel desktop before ingestion (Excel strips leading zeros from `'001'` -> `1`).
   - **DBeaver:** *Export Data -> CSV*, set Encoding = `UTF-8`, Quote always or strings = `"`, Format = `Raw` (avoid number reformatting).
   - **`sqlcmd` / `bcp`:** Use `-u` / `-f` UTF-8 options or Python `pyarrow`/DBeaver Parquet export (`pyarrow>=26.0.1`) so string codes stay verbatim.

---

## 2. Why Naive `SELECT TOP N` Breaks Foreign Keys (and How Anchor Sampling Fixes It)

Taking `SELECT TOP 1000 *` independently from `Orders` and `Customers` almost always breaks offline foreign-key discovery: the latest 1,000 orders may belong to customers created years ago that do **not** appear in the first 1,000 rows of `Customers`!

Instead, use **Anchor-Based Stratified Sampling** (included in `docs/sql/sqlserver_readonly_extract_kit.sql`):
1. Pick one central **Anchor Fact Table** (for example, the most recent `5,000` rows of `Orders`, `Invoices`, or `Incidents`).
2. Pull **only matching parent/dimension rows** (`WHERE customer_id IN (...)`, `WHERE site_code IN (...)`) and matching child detail rows (`WHERE order_id IN (...)`).
3. Result: A compact, fast offline extract (`5,000`–`25,000` rows) with **100% intact referential overlap** that faithfully mirrors production join behavior.

---

## 3. Step-by-Step `v0.3.0` Workflow

1. Run **Query 1** in `docs/sql/sqlserver_readonly_extract_kit.sql` and save the result as `priors/prior_schema_metadata.csv`.
2. Run **Query 2** (`sys.sql_modules`) and save the concatenated SQL definitions as `priors/prior_views_and_procs.sql` (if your team also keeps a folder of legacy `.sql` BI scripts or Data Dictionary `.csv`/`.xlsx` files, place them in `priors/` as well).
3. Adapt **Query 3** (Anchor Sample CTEs) to export your table snapshots into `samples/`.
4. Feed both folders into `ontology-engine` offline:
   ```powershell
   python -I -B bin/ontology-engine.pyz ingest corp ./samples
   python -I -B bin/ontology-engine.pyz ingest-priors corp ./priors
   python -I -B bin/ontology-engine.pyz profile corp
   python -I -B bin/ontology-engine.pyz explain corp --html .local/workspaces/corp/xai_report.html
   ```
5. Open `xai_report.html` to review **`Selected`**, **`Needs Repair`** (e.g., `'001'` vs `1` or missing composite keys with copy-ready `repair_sql_hint`), and **`Rejected`** decisions before running `scaffold` and `compile`.
