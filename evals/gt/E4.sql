-- E4: 2025-2026 corporate events and whether they have a source_doc_id in the KB manifest
SELECT event_id, event_date, event_category, source_doc_id,
       (source_doc_id IS NOT NULL AND source_doc_id <> '') AS has_kb_source
FROM corp_intel.corporate_events
WHERE event_date >= DATE '2025-01-01'
ORDER BY event_date, event_id;
