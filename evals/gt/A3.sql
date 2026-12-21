-- A3: diluted EPS for FY2025 (annual) and Q3 2026 (single quarter)
SELECT concept, unit, start_date, end_date, duration_days, value
FROM corp_intel.financial_facts
WHERE concept = 'EarningsPerShareDiluted' AND unit = 'USD/shares'
  AND is_latest_for_period = TRUE
  AND (
    (form = '10-K' AND fiscal_period = 'FY' AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31')
    OR (start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 80 AND 100)
  )
ORDER BY end_date, start_date;
