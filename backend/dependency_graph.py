"""Deterministic extraction and validation of Jira blocking dependencies.

Edge convention throughout this project: dependent -> prerequisite.
"""
from collections import defaultdict

BLOCKING = {"blocks", "is blocked by"}


def _is_epic(issue):
    return str(issue.get("issue_type", "")).strip().lower() == "epic"


def extract_dependency_edges(jira_issues):
    issues = {
        item.get("issue_key"): item for item in jira_issues
        if isinstance(item, dict) and item.get("issue_key")
    }
    edges, invalid = {}, []
    for current_key, issue in issues.items():
        if _is_epic(issue):
            continue
        for link in issue.get("issue_links") or []:
            if not isinstance(link, dict):
                continue
            relationship = " ".join(str(link.get("relationship", "")).lower().split())
            direction = str(link.get("direction", "")).upper()
            linked = link.get("linked_issue_key")
            if relationship not in BLOCKING or not linked:
                continue
            if direction == "INWARD" and relationship == "is blocked by":
                dependent, prerequisite = current_key, linked
            elif direction == "OUTWARD" and relationship == "blocks":
                dependent, prerequisite = linked, current_key
            else:
                invalid.append({"issue_key": current_key, "linked_issue_key": linked,
                                "direction": direction, "relationship": relationship,
                                "reason": "Unexpected direction/relationship combination"})
                continue
            if dependent == prerequisite:
                invalid.append({"issue_key": current_key, "linked_issue_key": linked,
                                "reason": "Self dependency"})
                continue
            if prerequisite in issues and _is_epic(issues[prerequisite]):
                continue
            edges[(dependent, prerequisite)] = {
                "dependent": dependent, "prerequisite": prerequisite,
                "relationship": relationship, "status": "EXISTING"}
    return {"edges": [edges[k] for k in sorted(edges)], "invalid_links": invalid}


def find_cycles(edges):
    adjacency = defaultdict(list)
    nodes = set()
    for edge in edges:
        a, b = edge["dependent"], edge["prerequisite"]
        adjacency[a].append(b)
        nodes.update((a, b))
    state, stack, cycles = {}, [], []
    def visit(node):
        state[node] = 1
        stack.append(node)
        for nxt in adjacency[node]:
            if state.get(nxt, 0) == 0:
                visit(nxt)
            elif state.get(nxt) == 1:
                cycle = stack[stack.index(nxt):] + [nxt]
                if cycle not in cycles:
                    cycles.append(cycle)
        stack.pop()
        state[node] = 2
    for node in sorted(nodes):
        if state.get(node, 0) == 0:
            visit(node)
    return cycles


def find_reverse_duplicates(edges):
    """Pairs (A,B) where both A->B and B->A are present."""
    pairs = {(e["dependent"], e["prerequisite"]) for e in edges}
    return sorted({tuple(sorted(p)) for p in pairs if (p[1], p[0]) in pairs})


def would_create_cycle(edges, dependent, prerequisite):
    """True when adding dependent -> prerequisite to `edges` would create a cycle."""
    candidate = list(edges) + [{"dependent": dependent, "prerequisite": prerequisite}]
    return any(dependent in cycle for cycle in find_cycles(candidate))


def validate_dependency_graph(edges, known_issue_keys=None):
    seen, duplicates, unknown = set(), [], set()
    known = set(known_issue_keys) if known_issue_keys is not None else None
    for edge in edges:
        key = (edge.get("dependent"), edge.get("prerequisite"))
        if key in seen:
            duplicates.append(key)
        seen.add(key)
        if key[0] == key[1]:
            duplicates.append(key)
        if known is not None:
            unknown.update(endpoint for endpoint in key if endpoint not in known)
    cycles = find_cycles(edges)
    reverse = find_reverse_duplicates(edges)
    return {"is_valid": not duplicates and not unknown and not cycles and not reverse,
            "duplicate_edges": [list(x) for x in duplicates],
            "reverse_duplicate_edges": [list(x) for x in reverse],
            "unknown_endpoints": sorted(unknown), "cycles": cycles}


def build_dependency_graph(jira_issues):
    extracted = extract_dependency_edges(jira_issues)
    keys = {x.get("issue_key") for x in jira_issues if isinstance(x, dict) and x.get("issue_key")}
    validation = validate_dependency_graph(extracted["edges"], keys)
    return {"nodes": sorted(keys), "edges": extracted["edges"],
            "invalid_links": extracted["invalid_links"], "validation": validation}
