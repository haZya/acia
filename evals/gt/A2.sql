-- A2: FY2025 vs FY2024 operating income and net income
WITH f AS (
  SELECT concept, end_date, value
  FROM corp_intel.financial_facts
  WHERE concept IN ('OperatingIncomeLoss', 'NetIncomeLoss')
    AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
    AND is_latest_for_period = TRUE
    AND ((start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31')
      OR (start_date = DATE '2024-01-01' AND end_date = DATE '2024-12-31'))
)
SELECT concept,
  MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) AS fy2025_usd,
  MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) AS fy2024_usd,
  MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) - MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) AS increase_usd,
  ROUND((MAX(CASE WHEN end_date = DATE '2025-12-31' THEN value END) / MAX(CASE WHEN end_date = DATE '2024-12-31' THEN value END) - 1) * 100, 2) AS increase_pct
FROM f GROUP BY concept ORDER BY concept;
