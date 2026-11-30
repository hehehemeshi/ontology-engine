# SQL Organization & Database Onboarding Template

A reusable playbook and fill-in-the-blank template for organizing analytical SQL and onboarding new engineers, analysts, or AI agents onto a database safely—distilled from semantic SQL guardrails, progressive-disclosure onboarding, and industrial case-study lessons.

---

## Part 1: SQL Organization Standard

### 1. Repository Layout for SQL & Semantics
Keep ad-hoc exploration separate from governed definitions:

```text
analytics-sql/
├── ontology.yaml              # Single source of truth: Terms, verified Joins, Metrics (draft | certified)
├── ONBOARDING.md              # Copy of Part 2 & Part 3 below filled in for this database
├── metrics/                   # Canonical certified metric queries (1 file per metric, tested against golden totals)
├── marts/                     # Reusable grain-aligned views / transformations
├── adhoc/                     # Scratch / exploratory queries (never imported by dashboards or agents)
└── tests/
    └── golden_reconciliations.sql  # Day-1 golden checks & CI regression assertions
```

### 2. Mandatory Header Block for Every Saved SQL File
Put a 5-line contract at the top of every saved query or metric so readers (and agents) never guess its grain or time window:

```sql
-- Metric / Query : open_order_net_revenue
-- Status         : certified            -- draft | certified (owner + date)
-- Row Grain      : 1 row per customer_id per calendar_month
-- Additivity     : additive (SUM-safe across customers and months; do NOT average ratios)
-- Time & Quality : order_created_at in UTC [month_start, next_month_start); excludes status = 'CANCELLED'
```

### 3. The "One CTE per Grain" Rule (Anti-Fanout Pattern)
Never `SUM` or `AVG` a parent table directly across a `1-to-many` join. Aggregate each detail table to the shared join key inside its own CTE first, then join the `1-row-per-key` CTEs:

```sql
-- BAD (Join Fanout: multiplies customer credit_limit by number of orders!)
SELECT c.customer_id, SUM(c.credit_limit) AS wrong_credit, SUM(o.amount) AS total_spend
FROM customers c
JOIN orders o ON c.customer_id = o.customer_id
GROUP BY c.customer_id;

-- GOOD (One CTE per grain -> join at identical 1-row-per-customer grain)
WITH orders_by_customer AS (
    SELECT
        customer_id,
        SUM(amount) AS total_spend,
        COUNT(*)    AS order_count
    FROM orders
    WHERE status = 'Open'
    GROUP BY customer_id
)
SELECT
    c.customer_id,
    c.credit_limit,
    COALESCE(o.total_spend, 0) AS total_spend,
    COALESCE(o.order_count, 0) AS order_count
FROM customers c
LEFT JOIN orders_by_customer o ON c.customer_id = o.customer_id;
```

### 4. Data Hygiene Rules in SQL
- **Non-additive ratios:** Always compute `SUM(numerator) * 1.0 / NULLIF(SUM(denominator), 0)` from base rows—never `AVG(row_ratio)`.
- **Missingness vs. zero:** Never `COALESCE(sensor_value, 0)` when `NULL` or quality codes (`No Good Data`, `N/A`) mean *unmeasured*. Report `COUNT(col)` (valid), `COUNT(*) - COUNT(col)` (missing), and quality-code counts separately.
- **Archive & copy isolation:** Prefix or move deprecated tables (`old_*`, `*_bak`, `*_2024_snapshot`) out of default search scope so queries never join stale copies to live tables.

---

## Part 2: 3-Tier Database Onboarding Card (Copy & Fill In)

> **Principle (Progressive Disclosure):** Do not hand new team members a raw 100-table ERD on Day 1. Give them **Tier 1** (what exists & what doesn't), **Tier 2** (how core tables join & calculate), and **Tier 3** (where the landmines are).

### Database Overview
- **Database / Workspace Name:** `{{workspace_name}}`
- **Owner / Data Steward:** `{{owner_name}}`
- **Last Verified Date:** `{{YYYY-MM-DD}}`
- **Read-Only Sandbox Access:** `{{connection instructions — never paste raw passwords/keys here}}`

### Tier 1: Domain Map & Scope Boundaries (Read First — 5 Mins)

#### Core Business Concepts (`certified` Terms)
| Business Term | Primary Table(s) | Row Grain (1 row = ...) | Plain-English Meaning |
| :--- | :--- | :--- | :--- |
| `{{Customer}}` | `{{customers}}` | `{{1 unique account}}` | `{{Active and historical B2B accounts}}` |
| `{{Order}}` | `{{orders}}` | `{{1 checkout header}}` | `{{Placed customer orders excluding cart drafts}}` |
| `{{Incident}}` | `{{list_of_incidents}}` | `{{1 equipment event}}` | `{{Logged compressor trip/fault events}}` |

#### Explicit Out-of-Scope / Unanswerable Questions
*(List concepts newcomers commonly assume exist, but this database does NOT have!)*
- ❌ **`{{Ad Spend / Marketing Attribution}}`:** Not tracked in this database (lives in `{{external_system}}`).
- ❌ **`{{Incident Repair / End Timestamp}}`:** Only incident *start* times are recorded; downtime duration cannot be computed from this source alone.

---

### Tier 2: Verified Join Paths & Canonical Metrics (Read Second — 10 Mins)

#### Default Join Recipes
| From -> To | Exact Join Condition | Cardinality | Fanout Warning? |
| :--- | :--- | :--- | :--- |
| `{{orders -> customers}}` | `orders.customer_id = customers.id` | `many_to_one` | Safe when aggregating `orders`; **fanout** if summing `customers` columns |
| `{{order_items -> orders}}` | `order_items.order_id = orders.order_id` | `many_to_one` | Pre-aggregate `order_items` in a CTE before joining to `orders` |

#### Canonical `certified` Metrics (Reuse—Do Not Reinvent)
| Metric ID | Business Name | Certified Formula / Filter Summary |
| :--- | :--- | :--- |
| `{{net_open_revenue}}` | `{{Net Open Revenue}}` | `SUM(amount)` on `orders` where `status = 'Open'` |

---

### Tier 3: "Data Reality & Trap Card" (Read Before Writing Queries)

Document real-world quirks so newcomers don't waste days rediscovering them:
1. **Casing & Code Formats:**
   - Leading-zero identifiers (e.g., `{{00123, 007}}`) are stored as **`TEXT`**, never integers.
   - Status values use exact Title/Upper case: `{{'Open', 'Closed'}}` (filtering `'open'` returns `0` rows).
2. **Timestamps & Timezones:**
   - Timezone: `{{UTC / Local naive Asia/Saigon — state whether DST or export offsets apply}}`.
   - Interval rule: `{{Daily slots represent [00:00, 24:00) / unverified PI summary interval}}`.
3. **Quality Codes & Sentinel Values:**
   - Non-numeric quality strings or sentinel numbers (`{{-999, [-11059] No Good Data}}`): `{{how to filter them out}}`.
4. **Tables to Ignore (Legacy / Staging / Copies):**
   - Do **not** query: `{{old_*, tmp_*, staging_*}}`.

---

## Part 3: Day-1 New Member Onboarding Checklist & Golden Self-Check

### Step 1: Safe Sandbox Setup (15 Mins)
- [ ] Obtain **read-only** database credentials or ingest the local snapshot into `ontology-engine`:
  ```powershell
  python -m ontology_engine workspaces
  python -m ontology_engine search {{workspace_name}} "{{keyword}}"
  ```
- [ ] Confirm credentials live only in `.env` / OS keychain (git-ignored, never committed to configs).
- [ ] If using an AI coding agent (Claude Code, Codex, `agy`), connect the read-only `ontology-engine` MCP server and enable the `ontology-analyst` skill so retrieval-scope, join-fanout, and 0-row filter probes are active.

### Step 2: Run the 5 "Golden Reconciliation" Queries (30 Mins)
Before writing any new report or feature, write SQL for these 5 warm-up questions yourself and verify your output matches the **Golden Expected Result** exactly (proving your joins, filters, casing, and timezones are aligned):

| # | Warm-Up Question | Concepts / Tables Tested | Golden Expected Result (As of `{{date}}`) |
| :---: | :--- | :--- | :--- |
| **1** | Count total active records in `{{primary_table}}` | Base table access & status filter | `{{e.g., 1,240 rows}}` |
| **2** | Total `{{certified_metric}}` for `{{fixed_closed_month}}` | Canonical metric filter & date bounds | `{{e.g., $48,920.50}}` |
| **3** | Join `{{parent_table}}` + `{{child_table}}` without fanout | 1-CTE-per-grain join discipline | `{{e.g., parent sum unchanged = $12,000}}` |
| **4** | Count missing / quality-flagged rows in `{{sensor_or_event_col}}` | NULL vs. quality string handling | `{{e.g., 697 quality rows, 0 coerced zeros}}` |
| **5** | Check an unanswerable question via `check-answerable` | Knowing schema boundaries | `{{Uncovered concept flagged cleanly}}` |

### Step 3: Contributing a New Metric or Table (`draft -> certified`)
1. Add new table mappings, joins, or SQL metrics to `ontology.yaml` with **`status: draft`**.
2. Run `python -m ontology_engine compile {{workspace_name}} ontology.yaml` to verify all columns, live joins, and read-only SQL syntax pass deterministically.
3. Add 1 reconciliation row to `tests/golden_reconciliations.sql` and have the data owner review and flip `status: certified`.
