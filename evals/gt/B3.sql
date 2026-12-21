-- B3: Q3 2026 operating margins by segment
SELECT segment, revenue_usd, operating_income_usd, operating_margin_pct
FROM corp_intel.segment_quarterly
WHERE fiscal_year = 2026 AND fiscal_period = 'Q3'
ORDER BY operating_margin_pct DESC;
