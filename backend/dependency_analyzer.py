"""Review the immediate blocking neighbours of semantically impacted issues."""
from collections import defaultdict
from dependency_graph import build_dependency_graph


def _impacts(change_analysis):
    direct, indirect = set(), set()
    items = change_analysis.get("impacts", []) if isinstance(change_analysis, dict) else []
    if not items and isinstance(change_analysis, dict):
        items = change_analysis.get("direct_impacts", []) + change_analysis.get("indirect_impacts", [])
    for item in items:
        if not isinstance(item, dict) or not item.get("issue_key"):
            continue
        cls = str(item.get("classification", "")).upper()
        if cls in {"DIRECT", "DIRECT_FUNCTIONAL_CHANGE"}:
            direct.add(item["issue_key"])
        elif cls in {"INDIRECT", "INDIRECT_FUNCTIONAL_CHANGE"}:
            indirect.add(item["issue_key"])
        # DEPENDENCY_ONLY, NO_FUNCTIONAL_CHANGE, UNCERTAIN and REVIEW_REQUIRED never seed
        # functional dependency review; they are handled by the dependency-change analysis.
    return direct, indirect - direct


def analyze_dependencies(change_analysis, jira_issues):
    graph = build_dependency_graph(jira_issues)
    issues = {x["issue_key"]: x for x in jira_issues if isinstance(x, dict) and x.get("issue_key")}
    direct, indirect = _impacts(change_analysis)
    outgoing, incoming = defaultdict(list), defaultdict(list)
    for edge in graph["edges"]:
        outgoing[edge["dependent"]].append(edge)
        incoming[edge["prerequisite"]].append(edge)
    candidates, seen = [], set()
    for affected in sorted(direct | indirect):
        if affected not in issues:
            continue
        for edge, neighbour, direction in (
            *((e, e["prerequisite"], "AFFECTED_ISSUE_DEPENDS_ON_THIS_ISSUE") for e in outgoing[affected]),
            *((e, e["dependent"], "THIS_ISSUE_IS_A_PREREQUISITE") for e in incoming[affected]),
        ):
            key = (edge["dependent"], edge["prerequisite"])
            if key in seen:
                continue
            seen.add(key)
            issue = issues.get(neighbour, {})
            candidates.append({"issue_key": neighbour, "summary": issue.get("summary", ""),
                "issue_type": issue.get("issue_type", ""), "relationship_source": affected,
                "relationship_type": "EXISTING_BLOCKING_DEPENDENCY",
                "dependency_direction": direction, "classification": "REQUIRES_REVIEW",
                "reason": "Review whether this existing blocking relationship changes because of the requirement update.",
                "evidence": {"dependent": edge["dependent"], "prerequisite": edge["prerequisite"]}})
    return {"direct_issue_keys": sorted(direct), "indirect_issue_keys": sorted(indirect),
        "affected_issue_keys": sorted(direct | indirect), "existing_dependency_edges": graph["edges"],
        "relationship_candidates": candidates, "graph_validation": graph["validation"],
        "invalid_jira_links": graph["invalid_links"],
        "summary": {"directly_affected": len(direct), "indirectly_affected": len(indirect),
                    "existing_dependencies": len(graph["edges"]),
                    "dependency_review_candidates": len(candidates),
                    "graph_valid": graph["validation"]["is_valid"]}}
