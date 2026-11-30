/*
 * ontology-engine v0.3.0 — SQL Server Read-Only Extraction Kit
 * Pure SELECT-only queries (zero DDL/DML writes). Safe for SSMS, DBeaver, or sqlcmd.
 * Run against a read-only replica when possible.
 */

SET TRANSACTION ISOLATION LEVEL READ COMMITTED;
SET LOCK_TIMEOUT 5000;

/* ============================================================================
 * QUERY 1: Export Schema Metadata, PKs, Single/Composite FKs & MS_Description
 * Save output as: priors/prior_schema_metadata.csv (UTF-8, quoted text)
 * ============================================================================ */
SELECT
    s.name                                         AS schema_name,
    t.name                                         AS table_name,
    c.column_id                                    AS ordinal_position,
    c.name                                         AS column_name,
    ty.name                                        AS data_type,
    c.max_length                                   AS max_length,
    c.is_nullable                                  AS is_nullable,
    MAX(CASE WHEN i.is_primary_key = 1 THEN 1 ELSE 0 END) AS is_primary_key,
    MAX(CASE WHEN i.is_unique = 1 THEN 1 ELSE 0 END)      AS is_unique_index,
    fk.name                                        AS fk_constraint_name,
    fkc.constraint_column_id                       AS fk_ordinal,
    OBJECT_SCHEMA_NAME(fkc.referenced_object_id)   AS fk_target_schema,
    OBJECT_NAME(fkc.referenced_object_id)          AS fk_target_table,
    rc.name                                        AS fk_target_column,
    CAST(ep_col.value AS NVARCHAR(4000))           AS ms_description,
    CAST(ep_tbl.value AS NVARCHAR(4000))           AS table_description
FROM sys.tables AS t
INNER JOIN sys.schemas AS s
    ON t.schema_id = s.schema_id
INNER JOIN sys.columns AS c
    ON t.object_id = c.object_id
INNER JOIN sys.types AS ty
    ON c.user_type_id = ty.user_type_id
LEFT JOIN sys.index_columns AS ic
    ON ic.object_id = c.object_id
    AND ic.column_id = c.column_id
LEFT JOIN sys.indexes AS i
    ON i.object_id = ic.object_id
    AND i.index_id = ic.index_id
LEFT JOIN sys.foreign_key_columns AS fkc
    ON fkc.parent_object_id = c.object_id
    AND fkc.parent_column_id = c.column_id
LEFT JOIN sys.foreign_keys AS fk
    ON fk.object_id = fkc.constraint_object_id
LEFT JOIN sys.columns AS rc
    ON rc.object_id = fkc.referenced_object_id
    AND rc.column_id = fkc.referenced_column_id
LEFT JOIN sys.extended_properties AS ep_col
    ON ep_col.major_id = t.object_id
    AND ep_col.minor_id = c.column_id
    AND ep_col.name = N'MS_Description'
LEFT JOIN sys.extended_properties AS ep_tbl
    ON ep_tbl.major_id = t.object_id
    AND ep_tbl.minor_id = 0
    AND ep_tbl.name = N'MS_Description'
WHERE t.is_ms_shipped = 0
GROUP BY
    s.name, t.name, c.column_id, c.name, ty.name, c.max_length, c.is_nullable,
    fk.name, fkc.constraint_column_id, fkc.referenced_object_id, rc.name,
    CAST(ep_col.value AS NVARCHAR(4000)), CAST(ep_tbl.value AS NVARCHAR(4000))
ORDER BY s.name, t.name, c.column_id;


/* ============================================================================
 * QUERY 2: Export View & Read-Procedure SQL for Historical JOIN Frequency Mining
 * Save concatenated definition column as: priors/prior_views_and_procs.sql
 * ============================================================================ */
SELECT
    s.name        AS schema_name,
    o.type_desc   AS object_type,
    o.name        AS object_name,
    m.definition  AS sql_definition
FROM sys.sql_modules AS m
INNER JOIN sys.objects AS o
    ON m.object_id = o.object_id
INNER JOIN sys.schemas AS s
    ON o.schema_id = s.schema_id
WHERE o.type IN ('V', 'P', 'IF', 'FN', 'TF')
  AND o.is_ms_shipped = 0
ORDER BY o.type_desc, s.name, o.name;


/* ============================================================================
 * QUERY 3: Anchor-Based Stratified Sampling Template (Preserves Foreign Keys)
 * Replace table/column names with your target anchor fact and dimension tables.
 * ============================================================================ */
-- Step 3A: Export recent Anchor Fact sample (save as samples/orders.csv)
WITH AnchorOrders AS (
    SELECT TOP (5000)
        order_id,
        customer_id,
        sales_emp_id,
        approver_emp_id,
        site_code,
        order_date,
        status,
        amount
    FROM dbo.Orders
    ORDER BY order_date DESC, order_id DESC
)
SELECT * FROM AnchorOrders;

-- Step 3B: Export matching Parent Customers (save as samples/customers.csv)
WITH AnchorOrders AS (
    SELECT TOP (5000) customer_id
    FROM dbo.Orders
    ORDER BY order_date DESC, order_id DESC
)
SELECT c.*
FROM dbo.Customers AS c
WHERE EXISTS (
    SELECT 1 FROM AnchorOrders AS a WHERE a.customer_id = c.customer_id
);

-- Step 3C: Export matching Employees with PII masking (save as samples/employees.csv)
WITH AnchorOrders AS (
    SELECT TOP (5000) sales_emp_id, approver_emp_id
    FROM dbo.Orders
    ORDER BY order_date DESC, order_id DESC
)
SELECT
    e.emp_id,
    e.department,
    e.role_title,
    CONVERT(VARCHAR(64), HASHBYTES('SHA2_256', CONCAT('salt_', e.email)), 2) AS email_sha256
FROM dbo.Employees AS e
WHERE e.emp_id IN (SELECT sales_emp_id FROM AnchorOrders)
   OR e.emp_id IN (SELECT approver_emp_id FROM AnchorOrders);
