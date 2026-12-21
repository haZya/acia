-- D2: trailing four reported quarters capex (Q4 2025 derived as FY2025 minus 9M 2025 YTD)
WITH c AS (
  SELECT
    (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND form = '10-K' AND fiscal_period = 'FY' AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-12-31')
    - (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND is_latest_for_period = TRUE AND start_date = DATE '2025-01-01' AND end_date = DATE '2025-09-30' AND duration_days BETWEEN 260 AND 290) AS q4_2025,
    (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND is_latest_for_period = TRUE AND start_date = DATE '2026-01-01' AND end_date = DATE '2026-03-31' AND duration_days BETWEEN 80 AND 100) AS q1_2026,
    (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND is_latest_for_period = TRUE AND start_date = DATE '2026-04-01' AND end_date = DATE '2026-06-30' AND duration_days BETWEEN 80 AND 100) AS q2_2026,
    (SELECT value FROM corp_intel.financial_facts WHERE concept = 'PaymentsToAcquireProductiveAssets' AND unit = 'USD'
       AND is_latest_for_period = TRUE AND start_date = DATE '2026-07-01' AND end_date = DATE '2026-09-30' AND duration_days BETWEEN 80 AND 100) AS q3_2026
)
SELECT q4_2025, q1_2026, q2_2026, q3_2026, q4_2025 + q1_2026 + q2_2026 + q3_2026 AS trailing_four_quarter_capex_usd FROM c;
