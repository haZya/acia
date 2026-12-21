-- B2: AWS share of consolidated net sales for FY2025 and FY2024
WITH cons AS (
  SELECT CAST(SUBSTR(CAST(end_date AS VARCHAR), 1, 4) AS INTEGER) AS fiscal_year, value AS consolidated_net_sales_usd
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
    AND form = '10-K' AND fiscal_period = 'FY' AND is_latest_for_period = TRUE
    AND end_date IN (DATE '2024-12-31', DATE '2025-12-31')
)
SELECT s.fiscal_year, s.revenue_usd AS aws_revenue_usd, c.consolidated_net_sales_usd,
       ROUND(s.revenue_usd / c.consolidated_net_sales_usd * 100, 2) AS aws_share_pct
FROM corp_intel.segment_quarterly s
JOIN cons c ON c.fiscal_year = s.fiscal_year
WHERE s.segment = 'AWS' AND s.fiscal_period = 'FY' AND s.fiscal_year IN (2024, 2025)
ORDER BY s.fiscal_year;
