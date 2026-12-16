"""Transparent, deterministic requirement-change impact baseline.

Milestone 1 intentionally does NOT use embeddings or an LLM. It is a
reference implementation against which later AI-assisted analysis can be tested.
"""

from __future__ import annotations

import json
import math
import re
from collections import deque
from pathlib import Path

import networkx as nx

STOPWORDS = {
    "a", "an", "and", "are", "at", "be", "by", "can", "customer", "customers",
    "for", "from", "in", "is", "it", "must", "of", "on", "or", "our", "should",
    "system", "the", "their", "to", "using", "via", "we", "with", "also", "add",
    "support", "supports", "will", "able", "become", "using", "new", "now", "only",
}

NORMALIZE = {
    "payments": "payment",
    "transactions": "transaction",
    "methods": "method",
    "services": "service",
    "tests": "test",
    "errors": "error",
    "providers": "provider",
    "cards": "card",
    "orders": "order",
}


def tokens(value: str) -> set[str]:
    """Tokenize textual requirement/ticket fields with minimal normalization."""
    words = re.findall(r"[a-z0-9]+", value.lower())
    return {NORMALIZE.get(word, word) for word in words if word not in STOPWORDS}


def load_issues(path: str | Path) -> list[dict]:
    with open(path, encoding="utf-8") as handle:
        issues = json.load(handle)
    if not isinstance(issues, list):
        raise ValueError("Expected a list of issue objects")
    return issues


def build_graph(issues: list[dict]) -> nx.DiGraph:
    """An edge dependency -> dependent means changes may propagate forward."""
    graph = nx.DiGraph()
    keys = [issue["key"] for issue in issues]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate issue keys in source data")
    known = set(keys)
    graph.add_nodes_from(keys)
    for issue in issues:
        for dependency in issue.get("depends_on", []):
            if dependency not in known:
                raise ValueError(f"{issue['key']} references unknown dependency {dependency}")
            graph.add_edge(dependency, issue["key"])
    return graph


def _similarity(query_tokens: set[str], issue: dict) -> float:
    issue_tokens = tokens(
        " ".join([issue.get("summary", ""), issue.get("description", ""),
                  issue.get("component", "")])
    )
    if not query_tokens or not issue_tokens:
        return 0.0
    # A basic lexical similarity, NOT a semantic/AI confidence score.
    return len(query_tokens & issue_tokens) / math.sqrt(len(query_tokens) * len(issue_tokens))


def analyze_change(
    old_requirement: str,
    new_requirement: str,
    issues: list[dict],
    max_seed_matches: int = 3,
    threshold: float = 0.15,
    propagation_depth: int = 1,
) -> dict:
    """Match ticket text, then include declared downstream dependencies.

    Linked results are *potential* impacts, not verified software changes.
    """
    if not old_requirement.strip() or not new_requirement.strip():
        raise ValueError("Provide both the original and updated requirements")
    if old_requirement.strip() == new_requirement.strip():
        return {"changed_terms": [], "candidates": []}

    previous = tokens(old_requirement)
    current = tokens(new_requirement)
    added = sorted(current - previous)
    removed = sorted(previous - current)
    if not added and not removed:
        return {"changed_terms": [], "candidates": []}

    graph = build_graph(issues)
    by_key = {issue["key"]: issue for issue in issues}
    ranked = sorted(
        ((issue["key"], _similarity(current, issue)) for issue in issues),
        key=lambda item: (-item[1], item[0]),
    )
    seeds = [(key, score) for key, score in ranked if score >= threshold][:max_seed_matches]
    found: dict[str, dict] = {}

    for key, score in seeds:
        issue = by_key[key]
        matching = sorted(current & tokens(
            " ".join([issue.get("summary", ""), issue.get("description", ""),
                      issue.get("component", "")])
        ))
        found[key] = {
            "key": key, "summary": issue["summary"], "component": issue["component"],
            "origin": "Text match", "evidence": f"Shared terms: {', '.join(matching)}",
            "lexical_score": round(score, 3), "path": [key],
        }

    for key, _ in seeds:
        queue = deque([(key, [key])])
        while queue:
            node, path = queue.popleft()
            if len(path) - 1 >= propagation_depth:
                continue
            for dependent in sorted(graph.successors(node)):
                if dependent in path:
                    continue
                next_path = [*path, dependent]
                if dependent not in found:
                    issue = by_key[dependent]
                    found[dependent] = {
                        "key": dependent, "summary": issue["summary"],
                        "component": issue["component"], "origin": "Linked dependency",
                        "evidence": "Recorded dependency path: " + " -> ".join(next_path),
                        "lexical_score": None, "path": next_path,
                    }
                queue.append((dependent, next_path))

    results = sorted(
        found.values(),
        key=lambda obj: (obj["origin"] != "Text match",
                         -(obj["lexical_score"] or 0), obj["key"]),
    )
    return {"changed_terms": added + [f"removed: {term}" for term in removed],
            "candidates": results}
