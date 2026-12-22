-- ACIA verified query examples (template).
--
-- Execution notes for AWS Context ExecuteSql:
-- - Each example is a single read-only SELECT or WITH statement.
-- - Table identifiers are full AWS Glue table ARNs from the S3 Tables catalog,
--   in double quotes. The tracked template uses TABLE_ARN_* placeholders;
--   scripts/context_provision.py renders the real ARNs at provisioning time
--   into an untracked file (artifacts/context/query_examples.rendered.sql).
-- - Quote every identifier: ExecuteSql converts unquoted identifiers to
--   uppercase, while S3 Tables column names are lowercase and case-sensitive.
-- - Monetary values in the tables are stored in USD units, not millions or
--   billions. Segment tables store revenue and operating income in USD too.
-- - Use single-quarter durations (duration_days BETWEEN 80 AND 100) for
--   quarterly XBRL facts and annual facts (form = '10-K', fiscal_period = 'FY')
--   for fiscal years. Never add legacy and current revenue tags for one period.

-- === example: q01_latest_annual_net_sales
-- Question: What were Amazon's consolidated net sales for the latest fiscal year in the snapshot (FY2025), and what were they in the prior fiscal year (FY2024)?
SELECT "end_date", "value" AS "net_sales_usd", "accession_number", "filed_date"
FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
WHERE "concept" = 'RevenueFromContractWithCustomerExcludingAssessedTax'
  AND "unit" = 'USD'
  AND "form" = '10-K'
  AND "fiscal_period" = 'FY'
  AND "is_latest_for_period" = TRUE
  AND "start_date" = DATE '2024-01-01' AND "end_date" = DATE '2024-12-31'
UNION ALL
SELECT "end_date", "value" AS "net_sales_usd", "accession_number", "filed_date"
FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
WHERE "concept" = 'RevenueFromContractWithCustomerExcludingAssessedTax'
  AND "unit" = 'USD'
  AND "form" = '10-K'
  AND "fiscal_period" = 'FY'
  AND "is_latest_for_period" = TRUE
  AND "start_date" = DATE '2025-01-01' AND "end_date" = DATE '2025-12-31'
ORDER BY "end_date";

-- === example: q02_quarterly_net_sales
-- Question: List consolidated net sales for the latest reported single quarters (about 90-day durations, excluding year-to-date facts) in chronological order, and compute the quarter-over-quarter growth rate.
WITH "quarterly" AS (
  SELECT "start_date", "end_date", "duration_days", "value" AS "net_sales_usd"
  FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
  WHERE "concept" = 'RevenueFromContractWithCustomerExcludingAssessedTax'
    AND "unit" = 'USD'
    AND "is_latest_for_period" = TRUE
    AND "duration_days" BETWEEN 80 AND 100
    AND "end_date" IN (DATE '2025-03-31', DATE '2025-06-30', DATE '2025-09-30', DATE '2026-03-31', DATE '2026-06-30', DATE '2026-09-30')
)
SELECT "end_date", "duration_days", "net_sales_usd",
       ROUND(("net_sales_usd" / LAG("net_sales_usd") OVER (ORDER BY "end_date") - 1) * 100, 2) AS "qoq_growth_pct"
FROM "quarterly"
ORDER BY "end_date";

-- === example: q03_income_and_eps
-- Question: What were operating income, net income, and diluted EPS for the latest fiscal year (FY2025) and for the latest reported quarter (Q3 2026)?
SELECT "concept", "unit", "start_date", "end_date", "duration_days", "form", "value" AS "reported_value"
FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
WHERE "concept" IN ('OperatingIncomeLoss', 'NetIncomeLoss', 'EarningsPerShareDiluted')
  AND "is_latest_for_period" = TRUE
  AND (
    ("form" = '10-K' AND "fiscal_period" = 'FY' AND "start_date" = DATE '2025-01-01' AND "end_date" = DATE '2025-12-31' AND "duration_days" >= 300)
    OR ("start_date" = DATE '2026-07-01' AND "end_date" = DATE '2026-09-30' AND "duration_days" BETWEEN 80 AND 100)
  )
ORDER BY "concept", "end_date";

-- === example: q04_cash_flow_and_capex
-- Question: What were operating cash flow and purchases of property and equipment (capex) for each of the last three fiscal years (FY2023-FY2025)?
SELECT EXTRACT(YEAR FROM "end_date") AS "period_end_year", "concept", "value" AS "amount_usd"
FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
WHERE "concept" IN ('NetCashProvidedByUsedInOperatingActivities', 'PaymentsToAcquireProductiveAssets')
  AND "unit" = 'USD'
  AND "form" = '10-K'
  AND "fiscal_period" = 'FY'
  AND "is_latest_for_period" = TRUE
  AND "is_annual_duration" = TRUE
  AND "end_date" IN (DATE '2023-12-31', DATE '2024-12-31', DATE '2025-12-31')
ORDER BY "end_date", "concept";

-- === example: q05_latest_four_quarters_segments
-- Question: For the latest four reported quarters, what were revenue, operating income, and operating margin for each reportable segment (North America, International, AWS)?
WITH "latest_quarters" AS (
  SELECT DISTINCT "fiscal_year", "fiscal_period", "period_end_date"
  FROM "{{TABLE_ARN_SEGMENT_QUARTERLY}}"
  WHERE "fiscal_period" <> 'FY'
  ORDER BY "period_end_date" DESC
  LIMIT 4
)
SELECT "s"."fiscal_year", "s"."fiscal_period", "s"."period_end_date", "s"."segment",
       "s"."revenue_usd", "s"."operating_income_usd", "s"."operating_margin_pct", "s"."source_accession"
FROM "{{TABLE_ARN_SEGMENT_QUARTERLY}}" AS "s"
JOIN "latest_quarters" AS "q"
  ON "q"."fiscal_year" = "s"."fiscal_year" AND "q"."fiscal_period" = "s"."fiscal_period"
ORDER BY "s"."period_end_date", "s"."segment";

-- === example: q06_aws_share_of_net_sales
-- Question: In the latest fiscal year (FY2025) and the prior fiscal year (FY2024), what share of consolidated net sales came from the AWS segment?
WITH "cons" AS (
  SELECT EXTRACT(YEAR FROM "end_date") AS "period_year", "value" AS "consolidated_net_sales_usd"
  FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
  WHERE "concept" = 'RevenueFromContractWithCustomerExcludingAssessedTax'
    AND "unit" = 'USD'
    AND "form" = '10-K'
    AND "fiscal_period" = 'FY'
    AND "is_latest_for_period" = TRUE
    AND "end_date" IN (DATE '2024-12-31', DATE '2025-12-31')
)
SELECT "s"."fiscal_year", "s"."revenue_usd" AS "aws_revenue_usd", "c"."consolidated_net_sales_usd",
       ROUND("s"."revenue_usd" / "c"."consolidated_net_sales_usd" * 100, 2) AS "aws_share_pct"
FROM "{{TABLE_ARN_SEGMENT_QUARTERLY}}" AS "s"
JOIN "cons" AS "c" ON "c"."period_year" = "s"."fiscal_year"
WHERE "s"."segment" = 'AWS' AND "s"."fiscal_period" = 'FY' AND "s"."fiscal_year" IN (2024, 2025)
ORDER BY "s"."fiscal_year";

-- === example: q07_segment_sum_vs_consolidated
-- Question: For the latest reported quarter (Q3 2026), what is the difference between the sum of the three segments' revenue and consolidated net sales?
WITH "seg" AS (
  SELECT SUM("revenue_usd") AS "segment_revenue_sum_usd"
  FROM "{{TABLE_ARN_SEGMENT_QUARTERLY}}"
  WHERE "fiscal_period" = 'Q3' AND "period_end_date" = DATE '2026-09-30'
),
"cons" AS (
  SELECT "value" AS "consolidated_net_sales_usd"
  FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
  WHERE "concept" = 'RevenueFromContractWithCustomerExcludingAssessedTax'
    AND "unit" = 'USD'
    AND "is_latest_for_period" = TRUE
    AND "start_date" = DATE '2026-07-01' AND "end_date" = DATE '2026-09-30'
)
SELECT "seg"."segment_revenue_sum_usd", "cons"."consolidated_net_sales_usd",
       "seg"."segment_revenue_sum_usd" - "cons"."consolidated_net_sales_usd" AS "difference_usd"
FROM "seg" CROSS JOIN "cons";

-- === example: q08_point_in_time_annual_net_sales
-- Question: Using only facts filed on or before 2025-12-31, what was Amazon's latest reported annual net sales figure and which filing reported it?
WITH "filed" AS (
  SELECT "end_date", "value" AS "net_sales_usd", "accession_number", "filed_date"
  FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
  WHERE "concept" = 'RevenueFromContractWithCustomerExcludingAssessedTax'
    AND "unit" = 'USD'
    AND "form" = '10-K'
    AND "fiscal_period" = 'FY'
    AND "filed_date" <= DATE '2025-12-31'
),
"ranked" AS (
  SELECT "filed".*, ROW_NUMBER() OVER (PARTITION BY "end_date" ORDER BY "filed_date" DESC, "accession_number" DESC) AS "rn"
  FROM "filed"
)
SELECT "end_date", "net_sales_usd", "accession_number", "filed_date"
FROM "ranked"
WHERE "rn" = 1
ORDER BY "end_date" DESC
LIMIT 1;

-- === example: q09_revenue_concept_overlap
-- Question: In which years do both the legacy SalesRevenueNet concept and the current RevenueFromContractWithCustomerExcludingAssessedTax concept have facts, and how many facts does each have per year?
SELECT EXTRACT(YEAR FROM "end_date") AS "end_year",
       SUM(CASE WHEN "concept" = 'SalesRevenueNet' THEN 1 ELSE 0 END) AS "legacy_fact_count",
       SUM(CASE WHEN "concept" = 'RevenueFromContractWithCustomerExcludingAssessedTax' THEN 1 ELSE 0 END) AS "current_fact_count"
FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
WHERE "concept" IN ('SalesRevenueNet', 'RevenueFromContractWithCustomerExcludingAssessedTax')
GROUP BY EXTRACT(YEAR FROM "end_date")
HAVING SUM(CASE WHEN "concept" = 'SalesRevenueNet' THEN 1 ELSE 0 END) > 0
   AND SUM(CASE WHEN "concept" = 'RevenueFromContractWithCustomerExcludingAssessedTax' THEN 1 ELSE 0 END) > 0
ORDER BY "end_year";

-- === example: q10_trailing_four_quarter_capex
-- Question: What were purchases of property and equipment (capex) for the trailing four reported quarters combined (Q4 2025 through Q3 2026)? Q4 2025 is derived as FY2025 annual capex minus 9-month 2025 year-to-date capex.
WITH "capex" AS (
  SELECT
    (SELECT "value" FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
      WHERE "concept" = 'PaymentsToAcquireProductiveAssets' AND "unit" = 'USD' AND "form" = '10-K' AND "fiscal_period" = 'FY'
        AND "is_latest_for_period" = TRUE AND "start_date" = DATE '2025-01-01' AND "end_date" = DATE '2025-12-31')
    - (SELECT "value" FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
      WHERE "concept" = 'PaymentsToAcquireProductiveAssets' AND "unit" = 'USD'
        AND "is_latest_for_period" = TRUE AND "start_date" = DATE '2025-01-01' AND "end_date" = DATE '2025-09-30' AND "duration_days" BETWEEN 260 AND 290) AS "q4_2025_capex_usd",
    (SELECT "value" FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
      WHERE "concept" = 'PaymentsToAcquireProductiveAssets' AND "unit" = 'USD'
        AND "is_latest_for_period" = TRUE AND "start_date" = DATE '2026-01-01' AND "end_date" = DATE '2026-03-31' AND "duration_days" BETWEEN 80 AND 100) AS "q1_2026_capex_usd",
    (SELECT "value" FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
      WHERE "concept" = 'PaymentsToAcquireProductiveAssets' AND "unit" = 'USD'
        AND "is_latest_for_period" = TRUE AND "start_date" = DATE '2026-04-01' AND "end_date" = DATE '2026-06-30' AND "duration_days" BETWEEN 80 AND 100) AS "q2_2026_capex_usd",
    (SELECT "value" FROM "{{TABLE_ARN_FINANCIAL_FACTS}}"
      WHERE "concept" = 'PaymentsToAcquireProductiveAssets' AND "unit" = 'USD'
        AND "is_latest_for_period" = TRUE AND "start_date" = DATE '2026-07-01' AND "end_date" = DATE '2026-09-30' AND "duration_days" BETWEEN 80 AND 100) AS "q3_2026_capex_usd"
)
SELECT "q4_2025_capex_usd", "q1_2026_capex_usd", "q2_2026_capex_usd", "q3_2026_capex_usd",
       "q4_2025_capex_usd" + "q1_2026_capex_usd" + "q2_2026_capex_usd" + "q3_2026_capex_usd" AS "trailing_four_quarter_capex_usd"
FROM "capex";
