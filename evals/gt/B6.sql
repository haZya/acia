-- B6: operating margin change from Q4 2025 (first) to Q3 2026 (last) by segment
WITH m AS (
  SELECT segment,
         MAX(CASE WHEN fiscal_year = 2025 AND fiscal_period = 'Q4' THEN operating_margin_pct END) AS first_margin_pct,
         MAX(CASE WHEN fiscal_year = 2026 AND fiscal_period = 'Q3' THEN operating_margin_pct END) AS last_margin_pct
  FROM corp_intel.segment_quarterly
  WHERE (fiscal_year = 2025 AND fiscal_period = 'Q4') OR (fiscal_year = 2026 AND fiscal_period = 'Q3')
  GROUP BY segment
)
SELECT segment, first_margin_pct, last_margin_pct, ROUND(last_margin_pct - first_margin_pct, 2) AS margin_change_pp
FROM m ORDER BY margin_change_pp DESC;
