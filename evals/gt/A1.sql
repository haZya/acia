-- A1: FY2025 vs FY2024 consolidated net sales (10-K FY annual facts)
WITH fy AS (
  SELECT end_date, value
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax'
    AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
    AND is_latest_for_period = TRUE
    AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31'
  UNION ALL
  SELECT end_date, value
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax'
    AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
    AND is_latest_for_period = TRUE
    AND start_date = DATE '2024-01-01' AND end_date = DATE '2024-12-31'
)
SELECT
  MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) AS fy2025_net_sales_usd,
  MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) AS fy2024_net_sales_usd,
  MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) - MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) AS increase_usd,
  ROUND((MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) / MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) - 1) * 100, 2) AS increase_pct
FROM fy;
