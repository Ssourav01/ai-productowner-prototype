import json
from pathlib import Path
import pytest
from impact import analyze_change, build_graph

ISSUES = json.loads(
    (Path(__file__).resolve().parents[1] / "data" / "sample_issues.json").read_text(encoding="utf-8")
)
ORIGINAL = "Checkout must support credit card payments."
REVISED = "Checkout must support credit card and PayPal payments."


def test_paypal_change_finds_payment_tickets():
    result = analyze_change(ORIGINAL, REVISED, ISSUES)
    keys = {r["key"] for r in result["candidates"]}
    assert {"PAY-101", "PAY-102", "PAY-105"}.issubset(keys)
    assert "paypal" in result["changed_terms"]


def test_unrelated_work_is_not_reported():
    result = analyze_change(ORIGINAL, REVISED, ISSUES)
    keys = {r["key"] for r in result["candidates"]}
    assert "PAY-104" not in keys
    assert "PAY-108" not in keys


def test_no_change_returns_empty():
    result = analyze_change(ORIGINAL, ORIGINAL, ISSUES)
    assert result["candidates"] == []


def test_graph_links_point_from_dependency_to_dependent():
    graph = build_graph(ISSUES)
    assert graph.has_edge("PAY-101", "PAY-102")
    assert not graph.has_edge("PAY-102", "PAY-101")


def test_unknown_dependencies_are_rejected():
    bad = [{"key": "A", "summary": "A", "description": "", "component": "Test",
            "depends_on": ["MISSING"]}]
    with pytest.raises(ValueError, match="unknown dependency"):
        build_graph(bad)


def test_empty_requirement_is_rejected():
    with pytest.raises(ValueError, match="both"):
        analyze_change("", REVISED, ISSUES)
