-- B4: FY2025 vs FY2024 revenue change by segment
WITH fy AS (
  SELECT segment,
         MAX(CASE WHEN fiscal_year = 2025 THEN revenue_usd END) AS fy2025_revenue_usd,
         MAX(CASE WHEN fiscal_year = 2024 THEN revenue_usd END) AS fy2024_revenue_usd
  FROM corp_intel.segment_quarterly
  WHERE fiscal_period = 'FY' AND fiscal_year IN (2024, 2025)
  GROUP BY segment
)
SELECT segment, fy2025_revenue_usd, fy2024_revenue_usd, fy2025_revenue_usd - fy2024_revenue_usd AS revenue_delta_usd
FROM fy ORDER BY revenue_delta_usd DESC;
