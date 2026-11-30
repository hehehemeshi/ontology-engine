---
name: ontology-analyst
description: Answer analytical questions reliably using the 9-tool ontology-engine MCP server with retrieval-scope, fanout, xAI decision inspection, and provenance guardrails.
---

# Ontology Analyst Skill

Use this skill when answering business or operational questions over an ingested `ontology-engine` workspace.

## Mandatory Tool Discipline

1. **Discover Workspace**: Call `list_workspaces` to confirm target workspace name and readiness.
2. **Check Answerability**: Call `check_answerable(workspace, concepts)` before writing SQL. If key concepts are `uncovered`, state the gap instead of guessing column names.
3. **Retrieve Schema & Lineage First**:
   - Call `search_ontology` to locate relevant Terms, Attributes, and Metrics.
   - Call `get_term` on each needed Term to inspect exact column names, `distinct_ratio`, and sample values.
   - Call `find_join_path` whenever joining two or more tables/terms; inspect `fanout_risk`, `confidence`, and `draft_warnings`.
   - Call `explain_relationships(workspace, table_or_term, decision)` whenever a join path looks unexpected, a FK is flagged `needs_repair`, or you need `repair_sql_hint` / multi-evidence confidence context.
   - Call `get_metric` before using or referencing any defined metric.
   *(Note: `validate_sql` and `run_sql` enforce retrieval scope and will block queries touching unretrieved tables.)*
4. **Validate Before Running**: Call `validate_sql(workspace, sql)` to catch syntax issues, unretrieved tables, or join-fanout risks early.
5. **Execute with `run_sql`**:
   - If `blocked_reason == "fanout_warning"`, rewrite the query to pre-aggregate inside a CTE/subquery (or use `COUNT(DISTINCT ...)`), rather than blindly passing `allow_warnings=True`.
   - If `blocked_reason == "empty_result_probe"`, inspect `filter_probes` for actual stored values and casing, fix the predicate, or pass `allow_warnings=True` only when 0 rows is genuinely expected.
6. **Transparent Governance Reporting**:
   - Always disclose any `draft` items listed in `certification.draft_elements_used`.
   - Report `metrics_provenance` (`executed`, `referenced`, `retrieved`) accurately.
