"""Dependency change analysis.

Direction everywhere:  DEPENDENT depends on PREREQUISITE  (prerequisite must be completed first).

Concepts kept strictly separate in the result:
  baseline_edges             all blocking dependencies currently in Jira
  unchanged_dependencies     baseline edges the change requests do not touch
  proposed_new_dependencies  edges the change requests add (target may be a candidate such as "U7")
  proposed_removed_dependencies
  proposed_conditional_dependencies  baseline edges that become conditional (condition stored explicitly)
  awaiting_clarification     statements that cannot be applied without a Product Owner answer
  rejected_proposals         LLM suggestions that failed deterministic validation, with the reason

The document structure (tables and explicit dependency sentences) is the primary evidence. The local LLM may
only *supplement* it, and every supplement must pass verbatim-evidence, endpoint, direction, baseline and cycle
checks. Nothing is ever written to Jira.
"""
import json
import re

import llm_service
from constants import (ASSUMPTION, DEP_ADDED, DEP_AWAITING, DEP_CONDITIONAL, DEP_REMOVED, DEP_UNCHANGED,
                       DEPENDENCY_EVIDENCE_ORIGINS, OPEN_QUESTION, REVIEW_STATUS)
from dependency_graph import build_dependency_graph, find_cycles, would_create_cycle
from dependency_statements import extract_dependency_statements
from json_utils import parse_json_object
from llm_service import LLMUnavailableError
from story_alias_resolver import build_alias_map, find_boundary_questions
from text_utils import containment, normalize_text, quote_in_text, tokenize


def _is_epic(issue):
    return str(issue.get("issue_type", "")).strip().lower() == "epic"


def get_requirement_category(requirement: dict) -> str:
    return str(requirement.get("category") or "").strip().upper()


def get_confirmed_requirements(requirements: list) -> list:
    """Assumptions and open questions never justify a dependency change."""
    return [r for r in requirements if r.get("origin") not in (ASSUMPTION, OPEN_QUESTION)
            and get_requirement_category(r) not in {"ASSUMPTION", "OPEN_QUESTION"}
            and r.get("origin") != "STORY_REFERENCE"]


def get_existing_dependency_edges(jira_issues: list) -> set:
    """Baseline Jira edges as {(dependent, prerequisite)}."""
    return {(e["dependent"], e["prerequisite"]) for e in build_dependency_graph(jira_issues)["edges"]}


# ---------------------------------------------------------------------------
# Record construction
# ---------------------------------------------------------------------------

def _record(dependent, prerequisite, change_type, *, baseline_exists, evidence, parent_crs, condition=None,
            reason="", source="DOCUMENT_STRUCTURE", confidence=1.0, blocking=None, related_open=None,
            status_note=None, extra=None, condition_req_id=None):
    dep_id, pre_id = dependent["id"], prerequisite["id"]
    target_is_new = prerequisite["kind"] == "CANDIDATE"
    record = {
        "name": f"{dep_id} depends on {pre_id}",
        "description": (f"{dep_id} requires {pre_id} to be completed first."
                        + (f" Condition: {condition}" if condition else "")),
        "dependent": dep_id, "dependent_kind": dependent["kind"],
        "prerequisite": pre_id, "prerequisite_kind": prerequisite["kind"],
        "direction": "DEPENDENT_DEPENDS_ON_PREREQUISITE",
        "change_type": change_type,
        # legacy field names (dependent = source, prerequisite = target)
        "source_issue_key": dep_id,
        "target_issue_key": None if target_is_new else pre_id,
        "target_is_new": target_is_new,
        "target_story_candidate": pre_id if target_is_new else "",
        "dependency_type": "DEPENDS_ON",
        "proposed_relationship": "NO_DEPENDENCY" if change_type == DEP_REMOVED else (
            "UNCERTAIN" if change_type == DEP_AWAITING else "SOURCE_DEPENDS_ON_TARGET"),
        "dependency_condition": condition or "",
        "condition": condition,
        "condition_rationale": next((e["text"] for e in evidence if e["requirement_id"] == condition_req_id),
                                    evidence[0]["text"] if (condition and evidence) else None) if condition else None,
        "condition_requirement_id": condition_req_id if condition else None,
        "baseline_edge_exists": baseline_exists,
        "evidence": evidence,
        "related_requirements": [e["requirement_id"] for e in evidence],
        "parent_change_requests": parent_crs,
        "reason": reason, "source": source, "confidence": confidence,
        "blocking_open_questions": blocking or [],
        "related_open_questions": related_open or [],
        "review_status": REVIEW_STATUS,
        "jira_write_performed": False,
    }
    if status_note:
        record["status_note"] = status_note
    if dependent["kind"] == "ISSUE" and prerequisite["kind"] == "ISSUE" and change_type in (DEP_ADDED, DEP_REMOVED):
        record["proposed_jira_link"] = {"link_type": "Blocks", "outward_issue": pre_id, "inward_issue": dep_id,
                                        "applied": False,
                                        "note": "Proposal only. Applying it requires explicit Product Owner approval."}
    if change_type == DEP_CONDITIONAL or condition:
        record["metadata_note"] = ("A plain Jira 'blocks' link cannot express a condition; store the condition "
                                   "and rationale as dependency metadata.")
    if extra:
        record.update(extra)
    return record


def _baseline_record(edge):
    dep = {"kind": "ISSUE", "id": edge["dependent"]}
    pre = {"kind": "ISSUE", "id": edge["prerequisite"]}
    return _record(dep, pre, DEP_UNCHANGED, baseline_exists=True, evidence=[], parent_crs=[],
                   reason="Existing Jira blocking dependency; not changed by the change requests.",
                   source="JIRA_BASELINE")


# ---------------------------------------------------------------------------
# LLM supplement (gated)
# ---------------------------------------------------------------------------

def _mentions(text: str, issue_key: str, issue: dict, alias_map: dict) -> bool:
    """Does the evidence text refer to the issue by label, key or (fuzzy) title?"""
    lowered = text or ""
    labels = [l for l, v in alias_map.get("labels", {}).items() if v["issue_key"] == issue_key]
    if issue_key in lowered or any(re.search(rf"\b{re.escape(l)}\b", lowered) for l in labels):
        return True
    title = issue.get("summary", "")
    if normalize_text(title) and normalize_text(title) in normalize_text(lowered):
        return True
    shared = tokenize(title) & tokenize(lowered)
    return len(shared) >= 2 and containment(title, lowered) >= 0.5


def _supplement_prompt(requirements, jira_issues, alias_map, baseline_edges, found):
    evidence = [{"requirement_id": r["requirement_id"], "origin": r["origin"], "text": r["source_text"]}
                for r in get_confirmed_requirements(requirements)]
    stories = [{"issue_key": i["issue_key"], "summary": i.get("summary", ""), "description": i.get("description", "")}
               for i in jira_issues if not _is_epic(i)]
    return f"""You are a software architect reviewing dependency changes.
DEPENDENCY DIRECTION: "A DEPENDS_ON B" means A is the dependent story and B is the prerequisite that must be
completed first. Never reverse it.

CONFIRMED REQUIREMENTS:
{json.dumps(evidence, indent=2, ensure_ascii=False)}

EXISTING JIRA STORIES:
{json.dumps(stories, indent=2, ensure_ascii=False)}

EXISTING BASELINE DEPENDENCIES (dependent -> prerequisite). Do NOT report these as new:
{json.dumps(sorted(baseline_edges))}

DEPENDENCY CHANGES ALREADY IDENTIFIED FROM THE DOCUMENT STRUCTURE (do not repeat):
{json.dumps(sorted(found))}

PROPOSED NEW STORY CANDIDATES (usable as prerequisite_key): {json.dumps(sorted(alias_map.get('candidates', {})))}

Report ONLY additional dependency changes that a confirmed requirement states explicitly. A dependency exists
only when the dependent story needs the prerequisite's output, decision or completion. Similarity between
stories, shared Epic membership or "relates to" is NOT a dependency. Every item must quote the requirement
text exactly. If nothing is explicitly stated, return an empty list.

Return JSON only:
{{"dependencies": [{{"dependent_key": "KEY", "prerequisite_key": "KEY or candidate id",
 "change_type": "ADDED | CONDITIONAL | REMOVED", "condition": "text or empty",
 "requirement_id": "REQ-...", "evidence_quote": "exact words from that requirement",
 "reason": "why", "confidence": 0.0}}]}}"""


def _llm_supplement(requirements, jira_issues, alias_map, baseline, found_keys, accepted_edges):
    """Return (accepted_records, rejected_records, warnings)."""
    issues = {i["issue_key"]: i for i in jira_issues if i.get("issue_key")}
    req_by_id = {r["requirement_id"]: r for r in requirements}
    prompt = _supplement_prompt(requirements, jira_issues, alias_map, baseline, found_keys)
    accepted, rejected, warnings = [], [], []
    try:
        data = parse_json_object(llm_service.generate_response(prompt, json_mode=True))
        items = data.get("dependencies")
        if not isinstance(items, list):
            raise ValueError("The response has no dependencies list.")
    except LLMUnavailableError:
        raise
    except ValueError as exc:
        warnings.append(f"LLM dependency supplement ignored (invalid response): {exc}")
        return accepted, rejected, warnings

    known_edges = set(baseline) | set(accepted_edges)
    current_edges = [{"dependent": d, "prerequisite": p} for d, p in known_edges]
    for item in items:
        def reject(reason):
            rejected.append({"proposal": item if isinstance(item, dict) else str(item), "reason": reason})

        if not isinstance(item, dict):
            reject("NOT_AN_OBJECT")
            continue
        dep_key, pre_key = item.get("dependent_key"), item.get("prerequisite_key")
        change = str(item.get("change_type", "")).upper()
        if change not in {DEP_ADDED, DEP_CONDITIONAL, DEP_REMOVED}:
            reject("INVALID_CHANGE_TYPE")
            continue
        if dep_key not in issues or _is_epic(issues[dep_key]):
            reject("UNKNOWN_OR_EPIC_DEPENDENT")
            continue
        pre_is_candidate = pre_key in alias_map.get("candidates", {})
        if not pre_is_candidate and (pre_key not in issues or _is_epic(issues[pre_key])):
            reject("UNKNOWN_OR_EPIC_PREREQUISITE_NO_INVENTED_ISSUES_ALLOWED")
            continue
        if dep_key == pre_key:
            reject("SELF_DEPENDENCY")
            continue
        requirement = req_by_id.get(item.get("requirement_id"))
        if not requirement or requirement.get("origin") not in DEPENDENCY_EVIDENCE_ORIGINS:
            reject("EVIDENCE_REQUIREMENT_MISSING_OR_NOT_CONFIRMED")
            continue
        text = requirement["source_text"]
        if not quote_in_text(item.get("evidence_quote", ""), text):
            reject("EVIDENCE_QUOTE_NOT_FOUND_IN_REQUIREMENT")
            continue
        if not _mentions(text, dep_key, issues[dep_key], alias_map) or not (
                pre_is_candidate and re.search(rf"\b{re.escape(pre_key)}\b", text)
                or (not pre_is_candidate and _mentions(text, pre_key, issues[pre_key], alias_map))):
            reject("EVIDENCE_DOES_NOT_REFERENCE_BOTH_ENDPOINTS")
            continue
        edge = (dep_key, pre_key)
        if (pre_key, dep_key) in baseline:
            reject("REVERSES_JIRA_BASELINE_DIRECTION")
            continue
        if change == DEP_ADDED and edge in baseline:
            reject("ALREADY_IN_JIRA_BASELINE_NOT_NEW")
            continue
        if edge in accepted_edges:
            continue  # already identified from the document structure
        if change in (DEP_CONDITIONAL, DEP_REMOVED) and edge not in baseline:
            reject("NO_BASELINE_EDGE_TO_CHANGE")
            continue
        if change == DEP_ADDED and would_create_cycle(current_edges, dep_key, pre_key):
            reject("WOULD_CREATE_CYCLE")
            continue
        confidence = item.get("confidence")
        confidence = min(float(confidence), 0.7) if isinstance(confidence, (int, float)) and not isinstance(
            confidence, bool) and 0 <= confidence <= 1 else 0.5
        dep = {"kind": "ISSUE", "id": dep_key}
        pre = {"kind": "CANDIDATE" if pre_is_candidate else "ISSUE", "id": pre_key}
        condition = str(item.get("condition") or "").strip() or None
        accepted.append(_record(dep, pre, change, baseline_exists=edge in baseline,
                                evidence=[{"requirement_id": requirement["requirement_id"], "text": text,
                                           "pattern": "LLM_VERIFIED_QUOTE"}],
                                parent_crs=[requirement["parent_change_request"]] if requirement.get(
                                    "parent_change_request") else [],
                                condition=condition, reason=str(item.get("reason") or ""), source="LLM_VALIDATED",
                                confidence=confidence))
        current_edges.append({"dependent": dep_key, "prerequisite": pre_key})
        accepted_edges.add(edge)
    return accepted, rejected, warnings


# ---------------------------------------------------------------------------
# Main analysis
# ---------------------------------------------------------------------------

def analyze_dependency_changes(requirements: list, jira_issues: list, alias_map: dict = None,
                               use_llm: bool = True) -> dict:
    if not isinstance(requirements, list) or not requirements:
        raise ValueError("No requirements were provided.")
    if not jira_issues:
        raise ValueError("No Jira issues were provided.")
    issues = {i["issue_key"]: i for i in jira_issues if i.get("issue_key")}
    if not issues:
        raise ValueError("No valid Jira issue keys were provided.")
    alias_map = alias_map or build_alias_map(requirements, jira_issues)

    graph = build_dependency_graph(jira_issues)
    baseline = {(e["dependent"], e["prerequisite"]) for e in graph["edges"]}
    statements = extract_dependency_statements(requirements, alias_map)
    boundaries = find_boundary_questions(requirements, alias_map)
    unresolved_by_cr = {}
    for r in requirements:
        if r.get("origin") in (OPEN_QUESTION, ASSUMPTION):
            for cr in ([r["parent_change_request"]] if r.get("parent_change_request") else []) + list(
                    r.get("related_change_requests") or []):
                unresolved_by_cr.setdefault(cr, [])
                if r["requirement_id"] not in unresolved_by_cr[cr]:
                    unresolved_by_cr[cr].append(r["requirement_id"])

    new, removed, conditional, awaiting, rejected, mismatches, warnings = [], [], [], [], [], [], []
    touched, accepted_edges, found_keys = set(), set(), set()
    current_edges = [{"dependent": d, "prerequisite": p} for d, p in baseline]

    for s in statements:
        dep, pre, kind = s["dependent"], s["prerequisite"], s["change_type"]
        edge = (dep["id"], pre["id"])
        parent_crs = s["parent_change_requests"]
        related_open = sorted({q for cr in parent_crs for q in unresolved_by_cr.get(cr, [])})
        blocking = [b["requirement_id"] for b in boundaries if pre["id"] in b["candidate_ids"]
                    or dep["id"] in b["candidate_ids"]]
        common = dict(baseline_exists=edge in baseline, evidence=s["evidence"], parent_crs=parent_crs,
                      related_open=related_open, blocking=blocking)

        if "UNRESOLVED" in (dep["kind"], pre["kind"]):
            awaiting.append(_record(dep, pre, DEP_AWAITING, reason=(
                "A document reference could not be mapped to a Jira issue or a declared story candidate."),
                condition=s["condition"], status_note="UNRESOLVED_ENDPOINT", **common))
            continue
        if any(e["kind"] == "ISSUE" and _is_epic(issues.get(e["id"], {})) for e in (dep, pre)):
            rejected.append({"proposal": f"{edge[0]} -> {edge[1]}", "reason": "EPIC_CANNOT_BE_A_DEPENDENCY_ENDPOINT"})
            continue
        if s["conflicting_change_types"]:
            warnings.append(f"Conflicting statements for {edge[0]} -> {edge[1]}: {s['conflicting_change_types']} "
                            f"vs {kind}; the strongest change type was used.")
        reverse_in_jira = (pre["id"], dep["id"]) in baseline
        if reverse_in_jira and edge not in baseline:
            rejected.append({"proposal": f"{edge[0]} -> {edge[1]}", "reason": "REVERSES_JIRA_BASELINE_DIRECTION"})
            continue

        if kind == DEP_UNCHANGED:
            if edge not in baseline:
                mismatches.append({"edge": list(edge), "issue": "DOCUMENT_SAYS_EXISTS_BUT_NOT_IN_JIRA",
                                   "requirement_ids": s["requirement_ids"]})
                awaiting.append(_record(dep, pre, DEP_AWAITING, reason=(
                    "The document says this dependency continues, but Jira has no such link. It is not added "
                    "automatically."), status_note="BASELINE_MISMATCH", **common))
            continue
        if kind == DEP_ADDED:
            if edge in baseline:
                mismatches.append({"edge": list(edge), "issue": "DOCUMENT_SAYS_NEW_BUT_ALREADY_IN_JIRA",
                                   "requirement_ids": s["requirement_ids"]})
                continue
            if would_create_cycle(current_edges, dep["id"], pre["id"]):
                rejected.append({"proposal": f"{edge[0]} -> {edge[1]}", "reason": "WOULD_CREATE_CYCLE"})
                continue
            record = _record(dep, pre, DEP_ADDED, condition=s["condition"], condition_req_id=s["condition_requirement_id"], reason=(
                "Stated explicitly by the change request: " + s["evidence"][0]["text"]), **common)
            if pre["kind"] == "CANDIDATE":
                record["dependency_status"] = ("PENDING_STORY_DECISION" if blocking else "PROPOSED_ON_CANDIDATE")
                record["candidate_note"] = (f"{pre['id']} is a proposed story, not a Jira issue. No Jira key was "
                                            "invented.")
            new.append(record)
            current_edges.append({"dependent": dep["id"], "prerequisite": pre["id"]})
            accepted_edges.add(edge)
            found_keys.add(f"{edge[0]}->{edge[1]}")
        elif kind == DEP_CONDITIONAL:
            if edge not in baseline:
                mismatches.append({"edge": list(edge), "issue": "CONDITIONAL_DEPENDENCY_NOT_IN_JIRA",
                                   "requirement_ids": s["requirement_ids"]})
                awaiting.append(_record(dep, pre, DEP_AWAITING, condition=s["condition"], reason=(
                    "The document makes a dependency conditional that does not exist in Jira."),
                    status_note="BASELINE_MISMATCH", **common))
                continue
            touched.add(edge)
            if not s["condition"]:
                awaiting.append(_record(dep, pre, DEP_AWAITING, reason=(
                    "The dependency becomes conditional but the condition is not stated."),
                    status_note="CONDITION_NOT_STATED", **common))
                continue
            conditional.append(_record(dep, pre, DEP_CONDITIONAL, condition=s["condition"],
                                       condition_req_id=s["condition_requirement_id"], reason=(
                "The existing dependency is retained but applies only under the stated condition."), **common))
            accepted_edges.add(edge)
            found_keys.add(f"{edge[0]}->{edge[1]}")
        elif kind == DEP_REMOVED:
            if edge not in baseline:
                warnings.append(f"Removal of {edge[0]} -> {edge[1]} ignored: no such baseline dependency.")
                continue
            touched.add(edge)
            removed.append(_record(dep, pre, DEP_REMOVED, reason=(
                "The change request states the dependency is no longer required. Proposal only."), **common))
            accepted_edges.add(edge)
            found_keys.add(f"{edge[0]}->{edge[1]}")

    if use_llm:
        extra, extra_rejected, extra_warnings = _llm_supplement(requirements, jira_issues, alias_map, baseline,
                                                                 found_keys, accepted_edges)
        for record in extra:
            {DEP_ADDED: new, DEP_CONDITIONAL: conditional, DEP_REMOVED: removed}[record["change_type"]].append(record)
            if record["change_type"] != DEP_ADDED:
                touched.add((record["dependent"], record["prerequisite"]))
        rejected.extend(extra_rejected)
        warnings.extend(extra_warnings)

    unchanged = [_baseline_record(e) for e in graph["edges"] if (e["dependent"], e["prerequisite"]) not in touched]
    key = lambda r: (r["dependent"], r["prerequisite"])
    for bucket in (new, removed, conditional, awaiting, unchanged):
        bucket.sort(key=key)

    all_edges = current_edges
    return {
        "direction": "DEPENDENT_DEPENDS_ON_PREREQUISITE",
        "baseline_edges": graph["edges"], "baseline_graph_validation": graph["validation"],
        "unchanged_dependencies": unchanged,
        "proposed_new_dependencies": new, "proposed_removed_dependencies": removed,
        "proposed_conditional_dependencies": conditional, "awaiting_clarification": awaiting,
        "rejected_proposals": rejected, "baseline_document_mismatches": mismatches, "warnings": warnings,
        "cycles_after_proposals": find_cycles(all_edges),
        "alias_map": alias_map,
        "summary": {"baseline": len(graph["edges"]), "unchanged": len(unchanged), "proposed_new": len(new),
                    "proposed_removed": len(removed), "proposed_conditional": len(conditional),
                    "awaiting_clarification": len(awaiting), "rejected": len(rejected)},
    }


def discover_new_dependencies(requirements: list, jira_issues: list) -> list:
    """Dependency *changes* caused by the requirements.

    Unchanged baseline dependencies are deliberately excluded (they used to leak into this list).
    """
    result = analyze_dependency_changes(requirements, jira_issues)
    return (result["proposed_new_dependencies"] + result["proposed_conditional_dependencies"]
            + result["proposed_removed_dependencies"] + result["awaiting_clarification"])
