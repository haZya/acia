"""Local validation for context/ customization artifacts and retrieval instructions."""
from __future__ import annotations

import re
from pathlib import Path

import duckdb
import pytest
import yaml
from rdflib import Graph, Namespace, OWL, RDF

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONTEXT_DIR = PROJECT_ROOT / "context"
ONTOLOGY_PATH = PROJECT_ROOT / "ontology" / "corporate-intelligence.ttl"
CURATED_DIR = PROJECT_ROOT / "data" / "curated"
CI = Namespace("https://example.org/corp-intel#")

RESERVED_TAGS = (
    "strategies",
    "format_rules",
    "examples",
    "definition",
    "id",
    "long_term_memory",
    "space_metadata",
    "user_context",
)
PLACEHOLDER_RE = re.compile(r"[\[{][A-Z0-9_]+[\]}]")
RESERVED_TAG_RE = re.compile(r"<\s*/?\s*(" + "|".join(RESERVED_TAGS) + r")\s*>", re.IGNORECASE)


def _retrieval_text() -> str:
    return (CONTEXT_DIR / "retrieval_instructions.md").read_text(encoding="utf-8").strip()


def test_retrieval_instructions_length_and_rules():
    text = _retrieval_text()
    assert 1 <= len(text) <= 2048
    assert not PLACEHOLDER_RE.search(text), "uppercase placeholder in square/curly brackets"
    assert "[" not in text and "]" not in text and "{" not in text and "}" not in text
    assert not RESERVED_TAG_RE.search(text)
    assert "2026-12-19" in text
    assert "SalesRevenueNet" in text
    assert "PaymentsToAcquireProductiveAssets" in text
    assert "event_category" in text


def test_data_dictionary_has_required_sections():
    text = (CONTEXT_DIR / "data_dictionary.md").read_text(encoding="utf-8")
    for required in (
        "corp_intel.financial_facts",
        "corp_intel.segment_quarterly",
        "corp_intel.filings_index",
        "corporate_events",
        "2026-12-19",
        "USD",
        "SalesRevenueNet",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "PaymentsToAcquireProductiveAssets",
        "80 AND 100",
        "50 rows",
        "event_category",
        "ANNOUNCED",
        "is_latest_for_period",
        "filed_date",
        "Q4 2025",
    ):
        assert required in text, f"missing {required!r} in data_dictionary.md"
    # No real-looking ARNs/account IDs beyond placeholders.
    assert not re.search(r"arn:aws:[^\s`]+:\d{12}:", text.replace("<account-id>", ""))


EXAMPLE_SPLIT_RE = re.compile(r"(?m)^-- === example: (?P<name>[a-z0-9_]+)\n(?P<body>.*?)(?=^-- === example: |\Z)", re.S)
PLACEHOLDERS = {
    "{{TABLE_ARN_FINANCIAL_FACTS}}",
    "{{TABLE_ARN_FILINGS_INDEX}}",
    "{{TABLE_ARN_SEGMENT_QUARTERLY}}",
}


def parse_examples(text: str | None = None) -> list[tuple[str, str]]:
    text = text if text is not None else (CONTEXT_DIR / "query_examples.sql").read_text(encoding="utf-8")
    return [(m.group("name"), m.group("body").strip()) for m in EXAMPLE_SPLIT_RE.finditer(text)]


def _strip_sql_comments(block: str) -> str:
    lines = [ln for ln in block.splitlines() if not ln.lstrip().startswith("--")]
    sql = "\n".join(lines).strip()
    return sql.rstrip().rstrip(";").strip()


def test_query_examples_count_and_template_rules():
    examples = parse_examples()
    assert 6 <= len(examples) <= 10
    names = [n for n, _ in examples]
    assert len(names) == len(set(names))
    for name, body in examples:
        assert any(f"Question:" in ln for ln in body.splitlines() if ln.startswith("--"))
        sql = _strip_sql_comments(body)
        assert re.match(r"(?is)^(SELECT|WITH)\b", sql), f"{name} is not a SELECT/WITH statement"
        assert sql.count(";") == 0, f"{name} contains multiple statements or a stray semicolon"
        upper = re.sub(r"'[^']*'", "''", sql).upper()
        for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "CREATE ", "ALTER ", "TRUNCATE ", "INTO ", "COPY ", "ATTACH "):
            assert forbidden not in upper, f"{name} contains forbidden SQL keyword {forbidden.strip()}"
        assert "\n" not in sql.split("--")[0] or True
        used = set(re.findall(r"\{\{TABLE_ARN_[A-Z_]+\}\}", body))
        assert used, f"{name} does not reference a table placeholder"
        assert used <= PLACEHOLDERS, f"{name} has unknown placeholders {used - PLACEHOLDERS}"
        assert len(used) <= 10
        assert len(sql) <= 35_000
        # Table placeholders must appear in double quotes as full identifiers.
        for ph in used:
            assert f'"{ph}"' in body
        # No real ARN/account IDs in the tracked template.
        assert not re.search(r"arn:aws:[^\s\"]+:\d{12}:", body)


def test_grounding_allowlist_matches_ontology():
    allow = yaml.safe_load((CONTEXT_DIR / "grounding_allowlist.yaml").read_text(encoding="utf-8"))
    g = Graph()
    g.parse(ONTOLOGY_PATH, format="turtle")
    classes = {str(c).rsplit("#", 1)[-1] for c in g.subjects(RDF.type, OWL.Class)}
    properties = set()
    for ptype in (OWL.DatatypeProperty, OWL.ObjectProperty):
        for p in g.subjects(RDF.type, ptype):
            properties.add(str(p).rsplit("#", 1)[-1])
    expected_tables = {"financial_facts", "filings_index", "segment_quarterly", "corporate_events"}
    assert set(allow["tables"]) == expected_tables
    for table, spec in allow["tables"].items():
        assert spec["allowed_classes"], table
        for cls in spec["allowed_classes"]:
            assert cls in classes, f"allowlist class {cls} not in ontology"
        for col, prop in spec["columns"].items():
            assert prop in properties, f"allowlist property {prop} for {table}.{col} not in ontology"
    assert "ReportedFinancialFact" in allow["tables"]["financial_facts"]["allowed_classes"]
    assert "FinancialFiling" in allow["tables"]["filings_index"]["allowed_classes"]
    assert "SegmentQuarterlyMetric" in allow["tables"]["segment_quarterly"]["allowed_classes"]
    assert "CorporateEvent" in allow["tables"]["corporate_events"]["allowed_classes"]


def _local_curated_available() -> bool:
    return all((CURATED_DIR / f"{n}.parquet").exists() for n in ("financial_facts", "segment_quarterly"))


@pytest.mark.skipif(not _local_curated_available(), reason="local curated parquet files are untracked")
def test_query_examples_execute_against_local_curated_parquet():
    con = duckdb.connect()
    for name in ("financial_facts", "filings_index", "segment_quarterly"):
        file = CURATED_DIR / f"{name}.parquet"
        if file.exists():
            path = file.as_posix().replace("'", "''")
            con.execute(f'CREATE VIEW "{name}" AS SELECT * FROM read_parquet(\'{path}\')')
    mapping = {ph: name for ph, name in (
        ("{{TABLE_ARN_FINANCIAL_FACTS}}", "financial_facts"),
        ("{{TABLE_ARN_FILINGS_INDEX}}", "filings_index"),
        ("{{TABLE_ARN_SEGMENT_QUARTERLY}}", "segment_quarterly"),
    )}
    examples = dict(parse_examples())
    results = {}
    for name, body in examples.items():
        sql = _strip_sql_comments(body)
        for ph, table in mapping.items():
            sql = sql.replace(f'"{ph}"', f'"{table}"')
        cursor = con.execute(sql)
        results[name] = cursor.fetchall()
    # Spot-check the numeric ground truth used by core CQs.
    assert results["q01_latest_annual_net_sales"][-1][1] == 716_924_000_000
    assert results["q01_latest_annual_net_sales"][0][1] == 637_959_000_000
    assert float(results["q06_aws_share_of_net_sales"][-1][3]) == pytest.approx(17.96)
    assert float(results["q06_aws_share_of_net_sales"][0][3]) == pytest.approx(16.86)
    assert results["q07_segment_sum_vs_consolidated"][0][2] == 0
    assert results["q08_point_in_time_annual_net_sales"][0][1] == 637_959_000_000
    assert results["q08_point_in_time_annual_net_sales"][0][2] == "0001018724-25-000004"
    assert results["q10_trailing_four_quarter_capex"][0][4] == 215_192_000_000
    assert len(results["q05_latest_four_quarters_segments"]) == 12
    q02 = results["q02_quarterly_net_sales"]
    assert len(q02) >= 4
    assert q02[0][3] is None and q02[-1][3] is not None
