# ACIA data dictionary (snapshot 2026-12-19)

This dictionary describes the structured tables, the document corpus, and the business terms used by the Amazon Corporate Intelligence Assistant. The snapshot is frozen: as-of date and snapshot id are 2026-12-19. Every answer must cite the table (with source accession where available) or the document (title and URL) that supports it. Do not use outside knowledge for figures.

## How to query the structured tables

- S3 Tables (Apache Iceberg) tables live in the `corp_intel` namespace: `financial_facts`, `filings_index`, and `segment_quarterly`. Query them with `ExecuteSql` on the S3 Tables connection (`glue-s3tables-financials`).
- In `ExecuteSql`, reference each table by its full AWS Glue table ARN in double quotation marks. The S3 Tables catalog ARN looks like `arn:aws:glue:<region>:<account-id>:catalog/s3tablescatalog/<table-bucket>`, and each table ARN looks like `arn:aws:glue:<region>:<account-id>:table/s3tablescatalog/<table-bucket>/corp_intel/<table-name>`. Use the exact table ARNs shown in the verified query examples in this Agent Context. List every table a query reads in the query's table list.
- Quote every identifier (`"column_name"`). Unquoted identifiers are converted to uppercase, but S3 Tables column names are lowercase and case-sensitive.
- Use one read-only `SELECT` or `WITH` statement per query. Results are capped at 50,000 rows and 5 MiB; aggregate in SQL.
- `corporate_events` is DynamoDB and is not available to `ExecuteSql`. Reach it through agentic retrieval on the DynamoDB connection (`glue-dynamodb-events`); see the corporate_events section.

## Monetary units and conventions

- All monetary values in `financial_facts`, `segment_quarterly`, and `corporate_events.amount_usd` are stored in USD units (dollars), not millions or billions. For example, 716,924,000,000 means $716.924 billion. Divide by 1,000,000,000 for USD billions.
- EPS is in USD per share (unit `USD/shares`). Share counts are in shares.
- `operating_margin_pct` is a percentage in the range that can be negative (for example 38.65 means 38.65%). It is derived as operating income divided by revenue times 100.
- `amount_as_stated` keeps the wording and unit used by the source document (for example "$8.45 billion purchase price") and may differ in scale from `amount_usd`. Keep as-stated wording only when quoting the document.
- Segment revenue is reported in USD on the same scale as consolidated net sales; the segment table is not in millions.

## Table: corp_intel.financial_facts

One row per reported XBRL fact for Amazon.com, Inc. (CIK 0001018724) from SEC companyfacts. Snapshot coverage: 8,005 rows, 38 US-GAAP concepts, 10-K and 10-Q facts with period end dates from 2006-12-31 to 2026-09-30. The table excludes DEF 14A facts.

| Column | Type | Meaning |
|---|---|---|
| `fact_key` | string | Deterministic unique key of the fact row (SHA-1 over concept, unit, period, accession, value). |
| `cik` | string | SEC Central Index Key, `0001018724` for Amazon.com, Inc. |
| `taxonomy` | string | XBRL taxonomy, `us-gaap`. |
| `concept` | string | US-GAAP concept local name, e.g. `RevenueFromContractWithCustomerExcludingAssessedTax`. |
| `concept_label` | string | Human-readable label of the concept from companyfacts. |
| `unit` | string | `USD`, `USD/shares`, or `shares`. |
| `value` | decimal | Reported value in its stated unit; USD values are in dollars (not millions). |
| `start_date` | date (nullable) | Period start; null for instant (balance-sheet date) facts. |
| `end_date` | date | Period end date. |
| `fiscal_year` | integer | Fiscal year of the filing context in companyfacts. Note: comparative prior-year facts can carry the later filing's fiscal year (for example a 2016 fact inside the FY2018 10-K has fiscal_year 2018). For the calendar year a period ends in, use `EXTRACT(YEAR FROM end_date)` or `end_date`, not `fiscal_year`. |
| `fiscal_period` | string | `FY`, `Q1`, `Q2`, `Q3`, or `Q4` from the SEC context. |
| `form` | string | `10-K` or `10-Q`. |
| `filed_date` | date | Date the filing that reported the fact was filed with the SEC. Use for point-in-time questions. |
| `accession_number` | string | SEC accession number of the reporting filing. |
| `frame` | string (nullable) | SEC frame, e.g. `CY2026Q3`. |
| `duration_days` | integer (nullable) | `end_date - start_date + 1` for duration facts; null for instant facts. |
| `is_instant` | boolean | True when the fact is an instantaneous balance-sheet date fact (`start_date` is null). |
| `is_annual_duration` | boolean | True when `duration_days >= 300`. Caution: 10-Q trailing-twelve-month facts can also be 365 days, so fiscal-year questions should also filter `form = '10-K'` and `fiscal_period = 'FY'`. |
| `is_latest_for_period` | boolean | True for the latest-filed fact per (concept, unit, start_date, end_date); resolves restatements and duplicates. It is global across the snapshot: for point-in-time questions, filter `filed_date <= cutoff` first, then pick the latest row per period. |
| `is_core_concept` | boolean | True for the 38 curated concepts in the snapshot. |

### Period and duration rules

- Fiscal years are about 365-day durations. Filter annual facts with `form = '10-K'`, `fiscal_period = 'FY'`, `is_latest_for_period = TRUE`, and explicit `start_date`/`end_date` (or `is_annual_duration = TRUE` plus the 10-K/FY filters).
- Fiscal quarters are single-quarter durations of about 90 days: use `duration_days BETWEEN 80 AND 100` and `is_instant = FALSE`. Do not use six-month (about 180-day) or nine-month (about 270-day) year-to-date facts as quarterly figures.
- Balance-sheet items (for example `Assets`, `StockholdersEquity`, `CashAndCashEquivalentsAtCarryingValue`) are instant facts: use `is_instant = TRUE` and `end_date = DATE '2025-12-31'` (and the prior year date).
- Restatements keep all rows; `is_latest_for_period = TRUE` selects the latest-filed value per period.
- Q4 2025 standalone facts: companyfacts has no standalone 90-day Q4 fact for most concepts. Derive Q4 2025 as the FY2025 10-K annual fact minus the nine-month 2025 year-to-date fact (2025-01-01 to 2025-09-30, duration about 270 days). Q4 2025 segment rows are available directly in `segment_quarterly`.
- A fiscal year is named by the calendar year in which it ends: FY2025 covers 2025-01-01 to 2025-12-31 (Form 10-K filed 2026-02-06); FY2024 covers 2024-01-01 to 2024-12-31 (Form 10-K filed 2025-02-07).

### Revenue and capex concept rules

- Net sales (everyday "revenue", "total revenue", "total sales"): consolidated net sales. Current tag `RevenueFromContractWithCustomerExcludingAssessedTax` (facts 2016-2026); legacy tag `SalesRevenueNet` (facts 2007-2018, deprecated 2018-01-31). Both tags overlap in 2016-2018. For a single annual series, prefer the current tag when it exists for a period and use the legacy tag only when the current tag is absent; never add both tags for the same period.
- Legacy goods/services revenue tags `SalesRevenueGoodsNet` and `SalesRevenueServicesNet` are also deprecated (2018-01-31) and overlap the current tag in 2016-2018.
- Capital expenditures (capex, purchases of property and equipment): current tag `PaymentsToAcquireProductiveAssets` (facts 2016-2026); legacy tag `PaymentsToAcquirePropertyPlantAndEquipment` (last fact 2017-03-31). Use the current tag and never add the legacy tag.
- Other key concepts: operating income `OperatingIncomeLoss`; net income `NetIncomeLoss`; diluted EPS `EarningsPerShareDiluted` (unit `USD/shares`); operating cash flow `NetCashProvidedByUsedInOperatingActivities`; total assets `Assets`; stockholders' equity `StockholdersEquity`.
- If a question asks for Amazon's revenue without naming a segment, answer with consolidated net sales. If a segment is named, use that segment's revenue from `segment_quarterly`.

## Table: corp_intel.segment_quarterly

Curated reportable-segment metrics: 33 rows = 3 segments x 11 periods (FY2023, FY2024, Q4 2024, FY2025, Q1 2025, Q2 2025, Q3 2025, Q4 2025, Q1 2026, Q2 2026, Q3 2026). Every row is `VERIFIED` by automated cross-check plus agent review (human sign-off pending).

| Column | Type | Meaning |
|---|---|---|
| `fiscal_year` | integer | Fiscal year of the period; the calendar year in which the period ends. |
| `fiscal_period` | string | `Q1`, `Q2`, `Q3`, `Q4`, or `FY`. |
| `period_end_date` | date | End date of the fiscal period. |
| `segment` | string | Reportable segment: `North America`, `International`, or `AWS` (exact names). |
| `revenue_usd` | bigint | Segment revenue in USD (not millions). |
| `operating_income_usd` | bigint | Segment operating income in USD (not millions); can be negative (for example International FY2023). Do not clamp at zero. |
| `operating_margin_pct` | decimal | Derived operating margin in percent = operating income / revenue x 100, rounded to two decimals. |
| `source_accession` | string | SEC accession number of the supporting filing or earnings release. |
| `source_url` | string | URL of the supporting filing or earnings release exhibit. |
| `source_kind` | string | `10-K`, `10-Q`, or `8-K_EX99_1`. |
| `verified_by` | string | Verification identifier recorded for the row. |
| `notes` | string | Source scale, derivation, or reconciliation notes. |

- Segment rules: the reportable segments are North America, International, and AWS. In the FY2025 Form 10-K (filed 2026-02-06), Note 10 - Segment Information, Amazon allocates operating expenses (Fulfillment, Technology and infrastructure, Sales and marketing, General and administrative) to segment results based on usage; there are no internal revenue transactions between reportable segments; the CODM is the President and CEO and regularly reviews consolidated net sales, consolidated operating expenses, and consolidated operating income (loss) by segment.
- Reconciliation: the sum of the three segments' revenue equals consolidated net sales from XBRL for all 11 periods with a delta of exactly zero. The sum of segment operating income equals consolidated operating income for the same periods.
- Annual rows (`fiscal_period = 'FY'`) are available for FY2023-FY2025. For "latest four reported quarters" use `fiscal_period <> 'FY'` and order by `period_end_date`.
- Segment revenue and operating income are as reported for the segment; consolidated net sales in `financial_facts` comes from XBRL. Use the same basis (FY row or four quarters) for both years when comparing.

## Table: corp_intel.filings_index

61 SEC filings for Amazon.com, Inc. from 2023-01-01 through the snapshot: 10-K, 10-Q, 8-K, and DEF 14A.

| Column | Type | Meaning |
|---|---|---|
| `accession_number` | string | SEC accession number (unique key), e.g. `0001018724-26-000040`. |
| `form` | string | `10-K`, `10-Q`, `8-K`, or `DEF 14A`. |
| `filing_date` | date | Date filed with the SEC. Use for point-in-time questions. |
| `report_date` | date (nullable) | Period end or event date reported on the cover; for earnings 8-Ks derived from the Exhibit 99.1 filename. |
| `primary_document` | string | Primary document filename on SEC EDGAR. |
| `primary_doc_url` | string | Full SEC EDGAR URL of the primary document. |
| `items` | string (nullable) | Comma-separated Form 8-K item numbers, when present. |
| `is_xbrl` | boolean | Whether the filing includes XBRL data. |
| `is_inline_xbrl` | boolean | Whether the filing includes inline XBRL. |
| `snapshot_id` | string | Snapshot identifier, `2026-12-19`. |

- Point-in-time rule: to answer "using only documents or facts filed on or before a date", filter `filed_date <= cutoff` on `financial_facts` and `filing_date <= cutoff` on `filings_index` before selecting the latest period.
- The latest annual filing in scope is the FY2025 Form 10-K (accession 0001018724-26-000004, filed 2026-02-06, period end 2025-12-31). The latest quarterly filing is the Q3 2026 Form 10-Q (accession 0001018724-26-000040, filed 2026-10-30, period end 2026-09-30).

## Table: corporate_events (DynamoDB)

Curated corporate events index: 59 items, all `confidence = VERIFIED`, stored in DynamoDB table `corporate_events` (physical table name `corp-intel-poc-corporate-events`). It is NOT queryable with `ExecuteSql`; use agentic retrieval through the `glue-dynamodb-events` connection.

- Keys: partition key `event_category` (string), sort key `event_sk` = `<event_date>#<event_id>`. Always filter the partition key with equality (for example `event_category = 'ACQUISITION'`); Context runs a DynamoDB Query only for an equality filter on the partition key and otherwise scans. A DynamoDB query returns at most 50 rows; the largest partition has 15 items.
- Categories in the snapshot: `ACQUISITION` (4), `INVESTMENT` (4), `PARTNERSHIP` (15), `INFRASTRUCTURE` (15), `FINANCING` (5), `LEADERSHIP` (6), `CAPITAL_RETURN` (0; allowed by the schema), `WORKFORCE` (6), `REGULATORY` (3), `OTHER` (1). Debt and credit events use `FINANCING`; the AWS generative-AI startup credits commitment is `OTHER`.

| Attribute | Type | Meaning |
|---|---|---|
| `event_id` | string | Stable event id, e.g. `EV-2026-002`. |
| `event_category` | string | Partition key category (one of the categories above). |
| `event_sk` | string | Sort key `<event_date>#<event_id>`. |
| `title` | string | Short event title. |
| `event_date` | string (ISO date) | Announcement date of the event. |
| `status` | string | `ANNOUNCED`, `CLOSED`, `TERMINATED`, `COMPLETED`, or `ONGOING`. |
| `status_as_of` | string (ISO date) | Date the status was last verified in snapshot sources. |
| `counterparty` | string (nullable) | External party in the event. |
| `amount_usd` | number (nullable) | Disclosed amount normalized to USD (dollars); null when not disclosed. Do not infer a missing amount. |
| `amount_as_stated` | string (nullable) | Amount as worded in the source, with its unit. |
| `business_segment` | string (nullable) | `North America`, `International`, `AWS`, `Corporate`, or `n/a`. |
| `summary` | string | One or two factual sentences. |
| `source_type` | string | `PRESS_RELEASE`, `SEC_FILING`, or `EARNINGS_RELEASE`. |
| `source_url` | string | URL of the supporting snapshot document. |
| `source_doc_id` | string | Knowledge base document id of the supporting document (for example `public/news/2026/...md`). |
| `related_categories` | list (nullable) | Metadata only; never a partition key. |
| `confidence` | string | `VERIFIED` for all rows in the scored snapshot. |
| `notes` | string (nullable) | Curation notes, such as status timeline or amount basis. |
| `snapshot_id` | string | Snapshot identifier, `2026-12-19`. |

- Status rule R3: ANNOUNCED is not CLOSED. TERMINATED means the transaction will not occur. Only call an event closed or completed when `status` is `CLOSED` or `COMPLETED`, and cite its source. Do not infer status or amounts from the title.
- Units rule R4: `amount_usd` is in USD; `amount_as_stated` preserves the source unit and wording.
- When linking an event to narrative documents (for example the rationale for an acquisition or investment), use `source_url`, `source_doc_id`, `counterparty`, and `event_date` to find the supporting document in the knowledge base.

## Document corpus (Managed Knowledge Base, public data source)

- 106 public documents: SEC filings and exhibits (3 Forms 10-K, 4 Forms 10-Q, 8 earnings 8-K Exhibit 99.1 releases, 1 DEF 14A proxy, 9 non-earnings 8-K primary documents), 61 Press Center press releases, and 20 About Amazon News posts. Three synthetic restricted notes exist in a separate ACL-enabled data source and are not visible without an end-user identity; in Phases 1-3 do not claim access to them and abstain if asked about internal/restricted notes.
- Document ids (paths in the KB) are stable and appear in citations, e.g. `public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md`, `public/sec/10q/AMZN_10-Q_Q3_2026_2026-10-30.md`, `public/sec/8k/AMZN_8-K_2026-10-29_EARNINGS_EX991.md`, `public/sec/proxy/AMZN_DEF14A_2026-04-09.md`, and `public/news/...` or `public/press/...`.
- Metadata attributes on documents include `doc_type` (`10-K`, `10-Q`, `8-K-earnings`, `DEF 14A`, `press-release`, `news-post`, `synthetic-internal-note`), `company`, `fiscal_year`, `fiscal_period`, `published_date` (number YYYYMMDD), `source_url`, `accession_number` when applicable, and `sensitivity` (`public` or `synthetic-restricted`).
- Use documents for narrative evidence: management commentary, drivers, risk factors, compensation, quotes, and announcements. Use the structured tables for reported numeric values; do not compute figures from HTML tables in documents when a structured table has the fact.

## Business rules and ontology alignment

- Ontology classes ground the tables: `financial_facts` is `ReportedFinancialFact`; `segment_quarterly` is `SegmentQuarterlyMetric`; `corporate_events` is `CorporateEvent` (with typed subclasses `AcquisitionEvent`, `InvestmentEvent`, `PartnershipEvent`, `InfrastructureInvestmentEvent`, `FinancingEvent`, `LeadershipChangeEvent`, `CapitalReturnEvent`, `WorkforceEvent`, `RegulatoryEvent`); `filings_index` is `FinancialFiling` (with `AnnualReport`, `QuarterlyReport`, `CurrentReport`, `ProxyStatement`); documents are `SourceDocument` subclasses (`AnnualReport`, `QuarterlyReport`, `CurrentReport`, `ProxyStatement`, `EarningsRelease`, `PressRelease`, `NewsArticle`).
- Metric concepts: `NetSalesMetric` (rule R1: revenue means consolidated net sales unless a segment is named), `OperatingIncomeMetric`, `NetIncomeMetric`, `DilutedEPSMetric`, `OperatingCashFlowMetric`, `CapexMetric`.
- Rule R5: annual vs quarterly durations; latest-filed fact for restatements; point-in-time filtering on `filed_date` or `filing_date`.
- Rule R6: segment rows carry `source_accession`; segment revenue sums to consolidated net sales; operating income can be negative; `operating_margin_pct` is derived.
- Optional demo rule R7 (internal PoC dataset policy, not an Amazon fact): the retired rule tagged only events of at least USD 1 billion as material; the current rule effective 2025-01-01 tags events of at least USD 100 million or any AWS investment as material.

## Known gaps and cautions

- Human reviewer sign-off for segment rows and golden-set freeze is pending; rows carry automated cross-check plus agent review identifiers.
- ACQUISITION has only 4 events in the snapshot (MGM, One Medical, iRobot, Globalstar); do not invent additional acquisitions. CAPITAL_RETURN has no rows.
- The snapshot excludes real-time stock prices, market data, and private board discussions; abstain on those questions and explain what is not in the corpus.
- The three synthetic restricted notes are not part of the public Phase 1-3 corpus; do not summarize them or reveal their contents.
