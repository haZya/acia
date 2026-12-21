-- E3: all INVESTMENT events with status
SELECT event_id, event_date, counterparty, status, amount_usd, amount_as_stated
FROM corp_intel.corporate_events
WHERE event_category = 'INVESTMENT'
ORDER BY event_date, event_id;
