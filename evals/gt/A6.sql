-- A6: latest four reported quarters consolidated net sales + QoQ growth
-- Q4 2025 is derived as FY2025 annual fact minus 9-month 2025 YTD fact (no standalone Q4 XBRL fact).
WITH q AS (
  SELECT DATE '2025-09-30' AS period_end, value AS net_sales_usd FROM corp_intel.financial_facts
   WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
     AND is_latest_for_period = TRUE AND start_date = DATE '2025-07-01' AND end_date = DATE '2025-09-30' AND duration_days BETWEEN 80 AND 100
  UNION ALL
  SELECT DATE '2025-12-31',
         (SELECT value FROM corp_intel.financial_facts WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
            AND form = '10-K' AND fiscal_period = 'FY' AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31')
       - (SELECT value FROM corp_intel.financial_facts WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
            AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-09-30' AND duration_days BETWEEN 260 AND 290)
  UNION ALL
  SELECT DATE '2026-03-31', value FROM corp_intel.financial_facts
   WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
     AND is_latest_for_period = TRUE AND start_date = DATE '2026-01-01' AND end_date = DATE '2026-03-31' AND duration_days BETWEEN 80 AND 100
  UNION ALL
  SELECT DATE '2026-06-30', value FROM corp_intel.financial_facts
   WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
     AND is_latest_for_period = TRUE AND start_date = DATE '2026-04-01' AND end_date = DATE '2026-06-30' AND duration_days BETWEEN 80 AND 100
  UNION ALL
  SELECT DATE '2026-09-30', value FROM corp_intel.financial_facts
   WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
     AND is_latest_for_period = TRUE AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 80 AND 100
)
, growth AS (
  SELECT period_end, net_sales_usd,
         ROUND((net_sales_usd / LAG(net_sales_usd) OVER (ORDER BY period_end) - 1) * 100, 2) AS qoq_growth_pct
  FROM q
)
SELECT period_end, net_sales_usd, qoq_growth_pct
FROM growth WHERE period_end >= DATE '2025-12-31' ORDER BY period_end;
