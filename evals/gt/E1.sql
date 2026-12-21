-- E1: point-in-time latest annual net sales using only facts filed on or before 2025-12-31
WITH filed AS (
  SELECT end_date, value, accession_number, filed_date, form, fiscal_period
  FROM corp_intel.financial_facts
  WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax' AND unit = 'USD'
    AND form = '10-K' AND fiscal_period = 'FY' AND filed_date <= DATE '2025-12-31'
), ranked AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY end_date ORDER BY filed_date DESC, accession_number DESC) AS rn
  FROM filed
)
SELECT end_date, value AS net_sales_usd, accession_number, filed_date
FROM ranked WHERE rn = 1 ORDER BY end_date DESC LIMIT 1;
