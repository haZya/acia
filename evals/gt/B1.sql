-- B1: AWS segment revenue, operating income and margin for latest four quarters
SELECT fiscal_year, fiscal_period, period_end_date, revenue_usd, operating_income_usd, operating_margin_pct
FROM corp_intel.segment_quarterly
WHERE segment = 'AWS' AND fiscal_period <> 'FY'
  AND period_end_date >= DATE '2025-12-31'
ORDER BY period_end_date;
