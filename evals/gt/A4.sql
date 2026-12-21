-- A4: operating cash flow and capex (current tag PaymentsToAcquireProductiveAssets) for FY2023-FY2025
SELECT concept, end_date, value
FROM corp_intel.financial_facts
WHERE concept IN ('NetCashProvidedByUsedInOperatingActivities', 'PaymentsToAcquireProductiveAssets')
  AND unit = 'USD' AND form = '10-K' AND fiscal_period = 'FY'
  AND is_latest_for_period = TRUE
  AND end_date IN (DATE '2023-12-31', DATE '2024-12-31', DATE '2025-12-31')
ORDER BY concept, end_date;
