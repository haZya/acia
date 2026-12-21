-- D3: acquisition/investment event with the largest disclosed amount
SELECT event_id, event_category, event_date, title, counterparty, status, amount_usd, amount_as_stated, source_doc_id
FROM corp_intel.corporate_events
WHERE event_category IN ('ACQUISITION', 'INVESTMENT') AND amount_usd IS NOT NULL
ORDER BY amount_usd DESC
LIMIT 3;
