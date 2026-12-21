-- F4: iRobot event record
SELECT event_id, event_date, title, counterparty, status, status_as_of, amount_usd, amount_as_stated, source_doc_id, notes
FROM corp_intel.corporate_events
WHERE event_id = 'EV-2022-002';
