-- E5: Q3 2026 consolidated net sales from XBRL
SELECT start_date, end_date, duration_days, value AS q3_2026_net_sales_usd, accession_number
FROM corp_intel.financial_facts
WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
  AND is_latest_for_period = TRUE AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30'
  AND duration_days BETWEEN 80 AND 100;
