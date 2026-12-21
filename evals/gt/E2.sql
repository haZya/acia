-- E2: all ACQUISITION events in chronological order
SELECT event_id, event_date, counterparty, status, amount_usd, amount_as_stated
FROM corp_intel.corporate_events
WHERE event_category = 'ACQUISITION'
ORDER BY event_date, event_id;
