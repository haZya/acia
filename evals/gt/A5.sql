-- A5: total assets and stockholders' equity at FY2025 and FY2024 year-end (instant facts)
SELECT concept, end_date, value
FROM corp_intel.financial_facts
WHERE concept IN ('Assets', 'StockholdersEquity') AND unit = 'USD'
  AND is_instant = TRUE AND is_latest_for_period = TRUE
  AND end_date IN (DATE '2024-12-31', DATE '2025-12-31')
ORDER BY concept, end_date;
