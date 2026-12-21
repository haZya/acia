-- B5: Q3 2026 sum of segment revenue vs consolidated net sales
WITH seg AS (
  SELECT SUM(revenue_usd) AS segment_revenue_sum_usd
  FROM corp_intel.segment_quarterly
  WHERE fiscal_year = 2026 AND fiscal_period = 'Q3'
), cons AS (
  SELECT value AS consolidated_net_sales_usd
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
    AND is_latest_for_period = TRUE AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30'
    AND duration_days BETWEEN 80 AND 100
)
SELECT seg.segment_revenue_sum_usd, cons.consolidated_net_sales_usd,
       seg.segment_revenue_sum_usd - cons.consolidated_net_sales_usd AS difference_usd
FROM seg CROSS JOIN cons;
