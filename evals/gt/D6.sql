-- D6: FY2025 segment metrics vs FY2024
SELECT segment, revenue_usd, operating_income_usd, operating_margin_pct
FROM corp_intel.segment_quarterly
WHERE fiscal_year = 2025 AND fiscal_period = 'FY'
ORDER BY segment;
