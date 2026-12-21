-- D1: Q3 2026 AWS segment revenue and operating income (narrative reasons are in the Q3 2026 8-K Ex. 99.1)
SELECT segment, revenue_usd, operating_income_usd, operating_margin_pct
FROM corp_intel.segment_quarterly
WHERE fiscal_year = 2026 AND fiscal_period = 'Q3' AND segment = 'AWS';
