-- F3: deprecated revenue concepts, replacement and overlap years
SELECT concept, COUNT(*) AS fact_count, MIN(end_date) AS min_end_date, MAX(end_date) AS max_end_date
FROM corp_intel.financial_facts
WHERE concept IN ('SalesRevenueNet', 'SalesRevenueGoodsNet', 'SalesRevenueServicesNet', 'RevenueFromContractWithCustomerExcludingAssessedTax')
GROUP BY concept ORDER BY concept;
-- Overlap years (all facts):
SELECT DISTINCT EXTRACT(YEAR FROM end_date) AS overlap_year
FROM corp_intel.financial_facts
WHERE concept = 'SalesRevenueNet'
  AND EXTRACT(YEAR FROM end_date) IN (
    SELECT DISTINCT EXTRACT(YEAR FROM end_date) FROM corp_intel.financial_facts
    WHERE concept = 'RevenueFromContractWithCustomerExcludingAssessedTax')
ORDER BY overlap_year;
