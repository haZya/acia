-- F2: annual net sales series with legacy/current dedup rule and CAGR
WITH annual AS (
  SELECT CAST(SUBSTR(CAST(end_date AS VARCHAR), 1, 4) AS INTEGER) AS fiscal_year, concept, value, filed_date,
         CASE WHEN concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' THEN 1 ELSE 0 END AS is_current
  FROM corp_intel.financial_facts
  WHERE concept IN ('RevenueFromContractWithCustomerExcludingAssessedTax', 'SalesRevenueNet')
    AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY' AND is_latest_for_period = TRUE
    AND is_annual_duration = TRUE
), ranked AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY fiscal_year ORDER BY is_current DESC, filed_date DESC) AS rn
  FROM annual
), series AS (
  SELECT fiscal_year, concept, value FROM ranked WHERE rn = 1
), bounds AS (
  SELECT MIN(fiscal_year) AS first_year, MAX(fiscal_year) AS last_year FROM series
)
SELECT b.first_year, f.value AS first_year_net_sales_usd, b.last_year, l.value AS last_year_net_sales_usd,
       b.last_year - b.first_year AS span_years,
       ROUND((POWER(CAST(l.value AS DOUBLE) / CAST(f.value AS DOUBLE), 1.0 / (b.last_year - b.first_year)) - 1) * 100, 2) AS cagr_pct,
       f.concept AS first_concept, l.concept AS last_concept
FROM bounds b
JOIN series f ON f.fiscal_year = b.first_year
JOIN series l ON l.fiscal_year = b.last_year;
