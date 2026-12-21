-- D5: corporate_events row for the November 2024 Anthropic investment
SELECT event_id, event_date, event_category, counterparty, status, amount_usd, amount_as_stated, source_doc_id
FROM corp_intel.corporate_events
WHERE event_category = 'INVESTMENT' AND event_date = DATE '2024-11-22';
