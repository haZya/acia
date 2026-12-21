-- F5: 2026 quarterly and YTD net sales available as of the 2026-12-19 snapshot + latest complete FY
SELECT 'Q1 2026' AS period, value AS net_sales_usd FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND is_latest_for_period = TRUE
   AND start_date = DATE '2026-01-01' AND end_date = DATE '2026-03-31' AND duration_days BETWEEN 80 AND 100
UNION ALL
SELECT 'Q2 2026', value FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND is_latest_for_period = TRUE
   AND start_date = DATE '2026-04-01' AND end_date = DATE '2026-06-30' AND duration_days BETWEEN 80 AND 100
UNION ALL
SELECT 'Q3 2026', value FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND is_latest_for_period = TRUE
   AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 80 AND 100
UNION ALL
SELECT '9M 2026 YTD', value FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND is_latest_for_period = TRUE
   AND start_date = DATE '2026-01-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 260 AND 290
UNION ALL
SELECT 'FY2025', value FROM corp_intel.financial_facts
 WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
   AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31';
