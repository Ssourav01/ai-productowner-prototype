"""Story proposals for Product Owner review. Nothing is written to Jira.

* Existing stories are never overwritten: every proposal is an append-only patch (a clearly separated,
  headed section) plus the verbatim acceptance criteria of the change request.
* Every affected story either gets a proposal or an explicit blocker (blocked_proposals).
* Dependency-only and unchanged stories get no functional update.
* Candidate stories whose boundary is unresolved are reported under deferred_candidates, not created.
"""
from constants import (ACCEPTANCE_CRITERION, ASSUMPTION, DEP_UNCHANGED, DIRECT, FUNCTIONAL_CLASSIFICATIONS,
                       INDIRECT, OPEN_QUESTION, REVIEW_REQUIRED, REVIEW_STATUS, UNCERTAIN)
from text_utils import normalize_text


def get_requirement_category(requirement: dict) -> str:
    return str(requirement.get("category") or "").strip().upper()


def get_confirmed_requirements(requirements: list) -> list:
    return [r for r in requirements if r.get("origin") not in (ASSUMPTION, OPEN_QUESTION, "STORY_REFERENCE")]


def _dependency_implications(issue_key, dependency_changes):
    out = []
    for record in dependency_changes or []:
        if record.get("change_type") == DEP_UNCHANGED:
            continue
        if issue_key in (record.get("dependent"), record.get("prerequisite")):
            role = "DEPENDENT" if record.get("dependent") == issue_key else "PREREQUISITE"
            out.append({"name": record["name"], "change_type": record["change_type"], "role_of_story": role,
                        "condition": record.get("condition"), "requirement_ids": record.get("related_requirements", [])})
    return out


def _addendum(issue, impact, criteria_by_cr, statements):
    lines = [f"--- PROPOSED CHANGE (pending Product Owner review; not applied) ---"]
    for cr_id, statement in statements.items():
        lines.append(f"{cr_id}: {statement['source_text']}")
        for criterion in criteria_by_cr.get(cr_id, []):
            lines.append(f"  - {criterion['text']}")
    return "\n".join(lines)


def generate_story_proposals(requirements: list, jira_issues: list, change_analysis: dict, missing_stories: list,
                             dependency_changes: list = None) -> dict:
    if not isinstance(requirements, list) or not requirements:
        raise ValueError("Requirements must be a non-empty list.")
    if not isinstance(change_analysis, dict):
        raise ValueError("Change analysis must be a dictionary.")
    if not isinstance(missing_stories, list):
        raise ValueError("Missing stories must be a list.")
    issues = {i["issue_key"]: i for i in jira_issues if i.get("issue_key")}
    by_id = {r["requirement_id"]: r for r in requirements}
    statements = {r["parent_change_request"]: r for r in requirements if r.get("origin") == "CHANGE_REQUEST"}

    updated, blocked = [], []
    for impact in change_analysis.get("impacts", []):
        key, cls = impact["issue_key"], impact["classification"]
        if key not in issues:
            raise ValueError(f"Impact analysis contains unknown Jira issue: {key}")
        functional = [a for a in impact.get("assessments", []) if a["classification"] in FUNCTIONAL_CLASSIFICATIONS]
        review = [a for a in impact.get("assessments", []) if a["classification"] in (REVIEW_REQUIRED, UNCERTAIN)]
        cr_ids = sorted({a["change_request_id"] for a in functional})
        unresolved = [r for r in requirements if r.get("origin") in (OPEN_QUESTION, ASSUMPTION) and (
            r.get("parent_change_request") in (cr_ids or [a["change_request_id"] for a in review])
            or set(r.get("related_change_requests") or []) & set(cr_ids or [a["change_request_id"] for a in review])
            or r["requirement_id"] in impact.get("blocking_open_questions", []))]
        unresolved_out = [{"requirement_id": r["requirement_id"], "origin": r["origin"], "text": r["source_text"]}
                          for r in unresolved]

        if cls in FUNCTIONAL_CLASSIFICATIONS:
            criteria_by_cr = {}
            for cr in cr_ids:
                stmt = statements[cr]
                criteria_by_cr[cr] = [{"requirement_id": c["requirement_id"], "text": c["source_text"]}
                                      for c in requirements if c.get("parent_requirement_id") == stmt["requirement_id"]
                                      and c.get("origin") == ACCEPTANCE_CRITERION]
            addendum = _addendum(issues[key], impact, criteria_by_cr, {cr: statements[cr] for cr in cr_ids})
            existing = issues[key].get("description", "") or ""
            direct_stories_for_cr = {cr: [i["issue_key"] for i in change_analysis["impacts"]
                                          if cr in i.get("parent_change_requests", [])
                                          and i["classification"] in FUNCTIONAL_CLASSIFICATIONS] for cr in cr_ids}
            updated.append({
                "issue_key": key, "existing_summary": issues[key].get("summary", ""),
                "proposed_summary": issues[key].get("summary", ""), "summary_change": None,
                "description_patch": {"operation": "APPEND_SECTION", "existing_description_preserved": True,
                                      "section_text": addendum, "applied": False},
                "proposed_description": (existing + "\n\n" + addendum).strip(),
                "reason": impact["reason"], "classification": cls,
                "related_requirements": sorted(set(impact["related_requirements"]) | {
                    c["requirement_id"] for cr in cr_ids for c in criteria_by_cr[cr]}),
                "parent_change_requests": cr_ids,
                "acceptance_criteria": [c for cr in cr_ids for c in criteria_by_cr[cr]],
                "acceptance_criteria_note": ("Criteria are copied verbatim from the change request; "
                                             "applicability to each affected story needs confirmation."
                                             if any(len(v) > 1 for v in direct_stories_for_cr.values()) else None),
                "dependency_implications": _dependency_implications(key, dependency_changes),
                "evidence": [a["requirement_evidence"] for a in functional],
                "rationale": [a["explanation"] for a in functional],
                "assumptions": [u for u in unresolved_out if u["origin"] == ASSUMPTION],
                "unresolved_questions": [u for u in unresolved_out if u["origin"] == OPEN_QUESTION],
                "needs_clarification_before_implementation": bool(unresolved_out),
                "review_status": REVIEW_STATUS, "status": "PROPOSED_FOR_REVIEW", "jira_write_performed": False,
            })
        elif cls in (REVIEW_REQUIRED, UNCERTAIN):
            blocked.append({
                "issue_key": key, "classification": cls, "status": "BLOCKED_PENDING_CLARIFICATION",
                "blocker": impact["reason"] or "Impact could not be established.",
                "blocking_open_questions": impact.get("blocking_open_questions", []),
                "unresolved_questions": [u for u in unresolved_out if u["origin"] == OPEN_QUESTION],
                "related_requirements": impact["related_requirements"],
                "review_status": REVIEW_STATUS,
            })

    new_stories, deferred = [], []
    for candidate in missing_stories:
        entry = {"candidate_id": candidate["candidate_id"], "status": candidate["status"],
                 "proposed_summary": candidate["title"], "proposed_description": candidate["description"],
                 "acceptance_criteria": candidate["acceptance_criteria"],
                 "related_requirements": candidate["related_requirements"],
                 "parent_change_requests": candidate["parent_change_requests"],
                 "related_dependencies": candidate["related_dependencies"],
                 "reason": candidate["reason"], "blocking_open_questions": candidate["blocking_open_questions"],
                 "review_status": REVIEW_STATUS, "jira_write_performed": False}
        (new_stories if candidate["creates_new_story"] else deferred).append(entry)

    return {"updated_stories": updated, "new_stories": new_stories, "blocked_proposals": blocked,
            "deferred_candidates": deferred,
            "summary": {"updates": len(updated), "blocked": len(blocked), "new_stories": len(new_stories),
                        "deferred_candidates": len(deferred)}}
