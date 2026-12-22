"""Local validation tests for the ACIA corporate intelligence ontology.

No AWS calls: parse the Turtle file with rdflib, lint AWS Context ontology
limits, and validate small in-memory data graphs with pyshacl.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from pyshacl import validate as shacl_validate
from rdflib import Graph, Literal, Namespace, RDF, RDFS, URIRef, XSD
from rdflib.collection import Collection

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ONTOLOGY_PATH = PROJECT_ROOT / "ontology" / "corporate-intelligence.ttl"
CI = Namespace("https://example.org/corp-intel#")
OWL = Namespace("http://www.w3.org/2002/07/owl#")
SH = Namespace("http://www.w3.org/ns/shacl#")
SKOS = Namespace("http://www.w3.org/2004/02/skos/core#")
DCTERMS = Namespace("http://purl.org/dc/terms/")
SCHEMA = Namespace("https://schema.org/")

MAX_FILE_BYTES = 400_000
MAX_CLASSES = 128
MAX_PROPS_PER_CLASS = 49
MAX_TOTAL_PROPERTIES = 2000
MAX_TRIPLES = 200_000


@pytest.fixture(scope="module")
def graph() -> Graph:
    g = Graph()
    g.parse(ONTOLOGY_PATH, format="turtle")
    return g


def _classes(g: Graph) -> set[URIRef]:
    return set(g.subjects(RDF.type, OWL.Class)) | set(g.subjects(RDF.type, RDFS.Class))


def _properties(g: Graph) -> set[URIRef]:
    props: set[URIRef] = set()
    for prop_type in (OWL.DatatypeProperty, OWL.ObjectProperty, OWL.AnnotationProperty, RDF.Property):
        props |= set(g.subjects(RDF.type, prop_type))
    return props


def _local(uri: URIRef) -> str:
    return str(uri).rsplit("#", 1)[-1].rsplit("/", 1)[-1]


def _superclasses(g: Graph, cls: URIRef) -> set[URIRef]:
    out: set[URIRef] = set()
    stack = list(g.objects(cls, RDFS.subClassOf))
    while stack:
        parent = stack.pop()
        if parent in out:
            continue
        out.add(parent)
        stack.extend(g.objects(parent, RDFS.subClassOf))
    return out


def _camel_lower(name: str) -> str:
    # DilutedEPSMetric -> dilutedEPSMetric; allow a tolerant match instead of
    # enforcing one acronym normalization convention.
    return name[0].lower() + name[1:]


def test_file_exists_and_size_within_limits():
    assert ONTOLOGY_PATH.exists()
    size = ONTOLOGY_PATH.stat().st_size
    assert 0 < size < MAX_FILE_BYTES


def test_parses_as_turtle_and_has_ontology_header(graph: Graph):
    ont = URIRef("https://example.org/corp-intel#")
    assert (ont, RDF.type, OWL.Ontology) in graph
    assert str(graph.value(ont, OWL.versionInfo)) == "1.0.1"


def test_no_owl_imports_anywhere(graph: Graph):
    assert list(graph.triples((None, OWL.imports, None))) == []
    text = ONTOLOGY_PATH.read_text(encoding="utf-8")
    assert "owl:imports" not in text


def test_only_expected_namespaces(graph: Graph):
    allowed = {
        str(CI),
        str(OWL),
        str(RDF),
        str(RDFS),
        str(XSD),
        str(SH),
        str(SKOS),
        str(DCTERMS),
        str(SCHEMA),
    }
    text = ONTOLOGY_PATH.read_text(encoding="utf-8")
    prefix_lines = re.findall(r"^@prefix\s+([A-Za-z0-9_-]+):\s+<([^>]+)>\s*\.", text, flags=re.M)
    assert prefix_lines
    for prefix, namespace in prefix_lines:
        assert namespace in allowed, f"unexpected @prefix {prefix}: {namespace}"
    for s, p, o in graph:
        for term in (s, p, o):
            if isinstance(term, URIRef):
                assert any(str(term).startswith(ns) for ns in allowed), f"unexpected IRI {term}"


def test_class_count_and_unique_names(graph: Graph):
    classes = _classes(graph)
    assert 25 <= len(classes) <= 36
    assert len(classes) <= MAX_CLASSES
    names = [_local(c) for c in classes]
    assert len(names) == len(set(names))
    for cls in classes:
        assert _local(cls)[0].isupper()
        assert graph.value(cls, RDFS.label) is not None
        assert graph.value(cls, SKOS.definition) is not None
        comment = graph.value(cls, RDFS.comment)
        assert comment is not None and len(str(comment)) >= 40
        assert str(graph.value(cls, SKOS.definition)).strip()


def test_every_class_has_its_own_identity_and_label_property(graph: Graph):
    """AWS Context does not inherit identity or label properties for subclasses."""
    props = _properties(graph)
    problems: list[str] = []
    for cls in sorted(_classes(graph), key=str):
        cls_name = _local(cls)
        expected_id = _camel_lower(cls_name) + "Id"
        direct_props = {p for p in props if cls in set(graph.objects(p, RDFS.domain))}
        own_ids = []
        for p in direct_props:
            rng = graph.value(p, RDFS.range)
            if (
                _local(p).lower() == expected_id.lower()
                and rng in (XSD.string, XSD.integer)
            ):
                own_ids.append(p)
        if not own_ids:
            problems.append(f"{cls_name}: no own string/integer identity property {expected_id}")
        # AWS Context expects a free-text property literally named name/label/title
        # scoped to the class (the shared ci:name property lists every class via
        # schema:domainIncludes, which Context treats like rdfs:domain).
        label_props = []
        for p in props:
            rng = graph.value(p, RDFS.range)
            name = _local(p)
            domains = set(graph.objects(p, RDFS.domain)) | set(graph.objects(p, SCHEMA.domainIncludes))
            if rng == XSD.string and name in ("name", "label", "title") and cls in domains:
                label_props.append(p)
        if not label_props:
            problems.append(f"{cls_name}: no free-text name/label/title property scoped to the class")
    assert problems == []


def test_property_hygiene_and_limits(graph: Graph):
    props = _properties(graph)
    assert len(props) <= MAX_TOTAL_PROPERTIES
    assert len(list(graph)) <= MAX_TRIPLES
    for prop in props:
        assert graph.value(prop, RDFS.label) is not None, prop
        assert graph.value(prop, RDFS.comment) is not None, prop
        assert graph.value(prop, RDFS.domain) is not None or graph.value(prop, SCHEMA.domainIncludes) is not None, prop
        assert graph.value(prop, RDFS.range) is not None, prop

    # Properties per class including inherited ones (through rdfs:subClassOf)
    # and the shared ci:name label property scoped via schema:domainIncludes.
    classes = _classes(graph)
    for cls in classes:
        lineage = {cls} | _superclasses(graph, cls)
        count = 0
        for prop in props:
            domains = set(graph.objects(prop, RDFS.domain))
            if prop == CI.name:
                domains |= set(graph.objects(prop, SCHEMA.domainIncludes))
            if domains & lineage:
                count += 1
        assert count <= MAX_PROPS_PER_CLASS, f"{_local(cls)} has {count} properties"
        assert count < 25, f"{_local(cls)} unexpectedly has {count} properties; review size budget"


def test_every_property_has_domain_and_class_docs_stay_under_truncation_limit(graph: Graph):
    props = _properties(graph)
    multi = {p: set(graph.objects(p, RDFS.domain)) for p in props}
    multi = {p: doms for p, doms in multi.items() if len(doms) > 1}
    # All rdfs:domain properties are scoped to one class; the shared free-text
    # ci:name label property uses schema:domainIncludes so RDFS inference never
    # types a named node as every class.
    assert multi == {}, f"unexpected multi-domain properties: {sorted(_local(p) for p in multi)}"
    name_scopes = set(graph.objects(CI.name, SCHEMA.domainIncludes))
    assert name_scopes == _classes(graph)
    assert (CI.name, RDF.type, OWL.DatatypeProperty) in graph
    assert (CI.name, RDFS.range, XSD.string) in graph
    # AWS Context truncates class documentation above 1024 characters.
    for cls in _classes(graph):
        total = sum(
            len(str(o))
            for pred in (RDFS.comment, SKOS.definition, SKOS.altLabel, SKOS.scopeNote)
            for o in graph.objects(cls, pred)
        )
        assert total <= 1024, f"{_local(cls)} documentation is {total} chars (>1024)"


def test_required_rules_and_synonyms_present(graph: Graph):
    def comment(cls_local: str) -> str:
        return str(graph.value(CI[cls_local], RDFS.comment))

    for rule_id, cls_local in (
        ("R1", "NetSalesMetric"),
        ("R2", "ReportableSegment"),
        ("R2", "SegmentQuarterlyMetric"),
        ("R3", "CorporateEvent"),
        ("R4", "ReportedFinancialFact"),
        ("R4", "SegmentQuarterlyMetric"),
        ("R6", "SegmentQuarterlyMetric"),
    ):
        assert rule_id in comment(cls_local), f"{rule_id} missing from {cls_local}"
    assert "R5" in comment("FiscalPeriod")
    assert "R5" in comment("ReportedFinancialFact")
    assert "R7" in comment("CorporateEvent")

    # R2 cites the FY2025 10-K segment note used in the frozen snapshot.
    r2 = comment("ReportableSegment")
    assert "FY2025 Form 10-K" in r2
    assert "2026-02-06" in r2
    assert "Note 10" in r2 and "Segment Information" in r2
    assert "North America, International, and AWS" in r2
    assert "no internal revenue transactions" in r2

    # R1 includes everyday synonyms in altLabel and definition text.
    nsm = CI["NetSalesMetric"]
    alt_labels = {str(o).lower() for o in graph.objects(nsm, SKOS.altLabel)}
    assert {"revenue", "total revenue", "total sales"} <= alt_labels
    definition = str(graph.value(nsm, SKOS.definition)).lower()
    assert "revenue" in definition and "net of returns" in definition and "assessed taxes" in definition

    # R7 retired rule is kept with replacement links.
    retired = CI["materialityRuleRetired"]
    current = CI["materialityRuleCurrent"]
    assert (retired, DCTERMS.isReplacedBy, current) in graph
    assert (current, DCTERMS.replaces, retired) in graph
    assert "retired 2025-01-01" in str(graph.value(retired, SKOS.note))


def test_shacl_shapes_cover_required_rules(graph: Graph):
    shapes = set(graph.subjects(RDF.type, SH.NodeShape))
    assert shapes
    targets = {graph.value(s, SH.targetClass) for s in shapes}
    for required in (
        CI.ReportableSegment,
        CI.FiscalPeriod,
        CI.FiscalYear,
        CI.FiscalQuarter,
        CI.ReportedFinancialFact,
        CI.SegmentQuarterlyMetric,
        CI.CorporateEvent,
    ):
        assert required in targets, f"no SHACL shape targets {required}"


def _shapes_and_paths(graph: Graph) -> list[tuple[URIRef, list[URIRef]]]:
    result = []
    for shape in graph.subjects(RDF.type, SH.NodeShape):
        paths = []
        for prop_shape in graph.objects(shape, SH.property):
            path = graph.value(prop_shape, SH.path)
            assert path is not None
            assert isinstance(path, URIRef) and path in _properties(graph)
            paths.append(path)
        result.append((shape, paths))
    return result


def test_shacl_paths_reference_declared_properties(graph: Graph):
    assert _shapes_and_paths(graph)


def _enum_values(graph: Graph, shape_class: URIRef, path: URIRef) -> set[str]:
    for shape in graph.subjects(SH.targetClass, shape_class):
        for ps in graph.objects(shape, SH.property):
            if graph.value(ps, SH.path) == path:
                in_list = graph.value(ps, SH["in"])
                if in_list is not None:
                    return {str(item) for item in Collection(graph, in_list)}
    raise AssertionError(f"no sh:in for {shape_class} {path}")


def test_shacl_enumerations_match_rules(graph: Graph):
    assert _enum_values(graph, CI.ReportableSegment, CI.name) == {"North America", "International", "AWS"}
    assert _enum_values(graph, CI.SegmentQuarterlyMetric, CI.segment) == {"North America", "International", "AWS"}
    assert _enum_values(graph, CI.SegmentQuarterlyMetric, CI.segmentFiscalPeriod) == {"Q1", "Q2", "Q3", "Q4", "FY"}
    assert _enum_values(graph, CI.CorporateEvent, CI.eventStatus) == {
        "ANNOUNCED",
        "CLOSED",
        "TERMINATED",
        "COMPLETED",
        "ONGOING",
    }


def _conforming_data() -> Graph:
    d = Graph()
    d.bind("ci", CI)
    d.add((CI.amazon, RDF.type, CI.Company))
    d.add((CI.amazon, CI.companyId, Literal("AMZN")))
    d.add((CI.amazon, CI.name, Literal("Amazon.com, Inc.")))
    d.add((CI.awsSegment, RDF.type, CI.ReportableSegment))
    d.add((CI.awsSegment, CI.reportableSegmentId, Literal("AWS")))
    d.add((CI.awsSegment, CI.name, Literal("AWS")))
    d.add((CI.fy2025, RDF.type, CI.FiscalYear))
    d.add((CI.fy2025, CI.fiscalYearId, Literal("FY2025")))
    d.add((CI.fy2025, CI.name, Literal("FY2025")))
    d.add((CI.fy2025, CI.periodStart, Literal("2025-01-01", datatype=XSD.date)))
    d.add((CI.fy2025, CI.periodEnd, Literal("2025-12-31", datatype=XSD.date)))
    d.add((CI.filing2025, RDF.type, CI.AnnualReport))
    d.add((CI.filing2025, CI.annualReportId, Literal("0001018724-26-000004")))
    d.add((CI.filing2025, CI.name, Literal("FY2025 Form 10-K")))
    d.add((CI.fact1, RDF.type, CI.ReportedFinancialFact))
    d.add((CI.fact1, CI.reportedFinancialFactId, Literal("fact-1")))
    d.add((CI.fact1, CI.name, Literal("FY2025 net sales")))
    d.add((CI.fact1, CI.hasConceptTag, Literal("RevenueFromContractWithCustomerExcludingAssessedTax")))
    d.add((CI.fact1, CI.hasValue, Literal(str(716_924_000_000), datatype=XSD.decimal)))
    d.add((CI.fact1, CI.unit, Literal("USD")))
    d.add((CI.fact1, CI.forPeriod, CI.fy2025))
    d.add((CI.fact1, CI.reportedIn, CI.filing2025))
    d.add((CI.row1, RDF.type, CI.SegmentQuarterlyMetric))
    d.add((CI.row1, CI.segmentQuarterlyMetricId, Literal("2026-Q3-AWS")))
    d.add((CI.row1, CI.name, Literal("AWS Q3 2026")))
    d.add((CI.row1, CI.segmentFiscalYear, Literal(2026, datatype=XSD.integer)))
    d.add((CI.row1, CI.segmentFiscalPeriod, Literal("Q3")))
    d.add((CI.row1, CI.segment, Literal("AWS")))
    d.add((CI.row1, CI.segmentRevenueUsd, Literal("45984000000", datatype=XSD.decimal)))
    d.add((CI.row1, CI.segmentOperatingIncomeUsd, Literal("-1580000000", datatype=XSD.decimal)))
    d.add((CI.row1, CI.operatingMarginPct, Literal("3.67", datatype=XSD.decimal)))
    d.add((CI.row1, CI.sourceAccession, Literal("0001018724-26-000040")))
    d.add((CI.doc1, RDF.type, CI.PressRelease))
    d.add((CI.doc1, CI.pressReleaseId, Literal("press-1")))
    d.add((CI.doc1, CI.name, Literal("Press release")))
    d.add((CI.event1, RDF.type, CI.AcquisitionEvent))
    d.add((CI.event1, CI.acquisitionEventId, Literal("EV-2026-001")))
    d.add((CI.event1, CI.name, Literal("Example acquisition")))
    d.add((CI.event1, CI.eventId, Literal("EV-2026-001")))
    d.add((CI.event1, CI.eventDate, Literal("2026-04-01", datatype=XSD.date)))
    d.add((CI.event1, CI.eventStatus, Literal("ANNOUNCED")))
    d.add((CI.event1, CI.sourceDocument, CI.doc1))
    d.add((CI.event1, CI.amountUsd, Literal("1000000000", datatype=XSD.decimal)))
    return d


def test_shacl_conforming_sample_passes(graph: Graph):
    conforms, results_graph, results_text = shacl_validate(
        _conforming_data(), shacl_graph=graph, ont_graph=graph, inference="rdfs", abort_on_first=False
    )
    assert conforms, results_text


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: (d.remove((CI.event1, CI.eventStatus, Literal("ANNOUNCED"))), d.add((CI.event1, CI.eventStatus, Literal("DONE")))),
        lambda d: d.add((CI.badSegment, RDF.type, CI.ReportableSegment)) or d.add((CI.badSegment, CI.reportableSegmentId, Literal("EU"))) or d.add((CI.badSegment, CI.name, Literal("Europe"))),
        lambda d: d.remove((CI.fact1, CI.reportedIn, CI.filing2025)),
        lambda d: d.add((CI.fact1, CI.hasValue, Literal("716.9", datatype=XSD.double))) or d.remove((CI.fact1, CI.hasValue, Literal(str(716_924_000_000), datatype=XSD.decimal))),
        lambda d: (d.remove((CI.row1, CI.segmentRevenueUsd, Literal("45984000000", datatype=XSD.decimal))), d.add((CI.row1, CI.segmentRevenueUsd, Literal("-1", datatype=XSD.decimal)))),
        lambda d: d.add((CI.event1, CI.amountUsd, Literal("-5", datatype=XSD.decimal))) or d.remove((CI.event1, CI.amountUsd, Literal("1000000000", datatype=XSD.decimal))),
        lambda d: d.remove((CI.row1, CI.sourceAccession, Literal("0001018724-26-000040"))),
    ],
)
def test_shacl_violations_are_detected(graph: Graph, mutate):
    data = _conforming_data()
    mutate(data)
    conforms, _, _ = shacl_validate(
        data, shacl_graph=graph, ont_graph=graph, inference="rdfs", abort_on_first=False
    )
    assert not conforms
