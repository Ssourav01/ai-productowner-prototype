"""Missing-story analysis.

A new story is only ever a *candidate*, and only when the document itself specifies a proposed capability
(origin PROPOSED_STORY_SPECIFICATION). Before a candidate is accepted it is compared with every existing story
(and with the stories already receiving updates) to catch functional duplicates even when titles differ. An open
question about whether the capability is separate from an existing story keeps it unresolved: it is reported but
never turned into confirmed work.

The local LLM is intentionally not used to invent new stories: free-form gap detection by a 7B model produced
duplicates in the past. Gaps not specified in the document are therefore not proposed automatically.
"""
from constants import (ACCEPTANCE_CRITERION, FUNCTIONAL_CLASSIFICATIONS, PROPOSED_STORY_SPECIFICATION, REVIEW_STATUS)
from story_alias_resolver import build_alias_map, find_boundary_questions
from text_utils import containment, jaccard, normalize_text

DUPLICATE_THRESHOLD = 0.6      # share of the candidate's content words found in an existing story
TITLE_DUPLICATE_THRESHOLD = 0.8

ST_BOUNDARY = "BOUNDARY_UNRESOLVED"
ST_DUPLICATE = "DUPLICATE_OF_EXISTING"
ST_CANDIDATE = "CANDIDATE_NEW_STORY"


def _is_epic(issue):
    return str(issue.get("issue_type", "")).strip().lower() == "epic"


def overlap_with_story(candidate_title: str, candidate_text: str, issue: dict) -> dict:
    story_text = f"{issue.get('summary', '')} {issue.get('description', '')}"
    return {"issue_key": issue["issue_key"],
            "title_containment": round(containment(candidate_title, issue.get("summary", "")), 2),
            "text_containment": round(containment(candidate_text, story_text), 2),
            "jaccard": round(jaccard(candidate_text, story_text), 2)}


def identify_missing_stories(requirements: list, jira_issues: list, dependencies: list,
                             change_analysis: dict = None, alias_map: dict = None) -> list:
    if not isinstance(requirements, list) or not requirements:
        raise ValueError("Requirements must be a non-empty list.")
    if not isinstance(jira_issues, list) or not jira_issues:
        raise ValueError("At least one Jira issue is required for coverage analysis.")
    if not isinstance(dependencies, list):
        raise ValueError("Dependencies must be a list.")

    alias_map = alias_map or build_alias_map(requirements, jira_issues)
    boundaries = find_boundary_questions(requirements, alias_map)
    stories = [i for i in jira_issues if i.get("issue_key") and not _is_epic(i)]
    updated = {i["issue_key"] for i in (change_analysis or {}).get("impacts", [])
               if i.get("classification") in FUNCTIONAL_CLASSIFICATIONS}

    result = []
    for spec in (r for r in requirements if r.get("origin") == PROPOSED_STORY_SPECIFICATION):
        label = spec.get("candidate_label") or spec["requirement_id"]
        title = spec.get("candidate_title") or label
        criteria = [r for r in requirements if r.get("parent_requirement_id") == spec["requirement_id"]
                    and r.get("origin") == ACCEPTANCE_CRITERION]
        text = " ".join([title, spec["source_text"]] + [c["source_text"] for c in criteria])
        overlaps = sorted((overlap_with_story(title, text, s) for s in stories),
                          key=lambda o: (-o["text_containment"], o["issue_key"]))
        duplicates = [o for o in overlaps if o["title_containment"] >= TITLE_DUPLICATE_THRESHOLD
                      or o["text_containment"] >= DUPLICATE_THRESHOLD]
        blocking = [b for b in boundaries if label in b["candidate_ids"]]
        crs = list(dict.fromkeys(c for c in ([spec.get("parent_change_request")]
                                              + list(spec.get("related_change_requests") or [])) if c))

        if blocking:
            status, coverage = ST_BOUNDARY, "UNCERTAIN"
            reason = ("An open question asks whether this capability is separate from existing story "
                      + ", ".join(sorted({k for b in blocking for k in b["issue_keys"]}))
                      + ". The boundary is unresolved, so no separate story is created.")
        elif duplicates:
            status, coverage = ST_DUPLICATE, "FULLY_COVERED"
            reason = ("The specification overlaps strongly with existing story "
                      + ", ".join(d["issue_key"] for d in duplicates) + ".")
        else:
            status, coverage = ST_CANDIDATE, "NOT_COVERED"
            reason = "No existing story covers the specified capability."
        result.append({
            "candidate_id": label, "title": title, "description": spec["source_text"],
            "acceptance_criteria": [{"requirement_id": c["requirement_id"], "text": c["source_text"]} for c in criteria],
            "status": status, "coverage_status": coverage, "reason": reason,
            "creates_new_story": status == ST_CANDIDATE,
            "coverage_evidence": [{"issue_key": o["issue_key"], "explanation": (
                f"title overlap {o['title_containment']}, text overlap {o['text_containment']}")} for o in overlaps[:3]],
            "overlapping_issue_keys": [d["issue_key"] for d in duplicates],
            "overlaps_with_proposed_updates": [d["issue_key"] for d in duplicates if d["issue_key"] in updated],
            "related_requirements": [spec["requirement_id"]] + [c["requirement_id"] for c in criteria],
            "specification_requirement_id": spec["requirement_id"],
            "parent_change_requests": crs,
            "related_dependencies": [d["name"] for d in dependencies
                                     if d.get("prerequisite") == label or d.get("dependent") == label],
            "blocking_open_questions": [b["requirement_id"] for b in blocking],
            "assumptions": [], "review_status": REVIEW_STATUS,
        })
    print(f"Missing story analysis: {len(result)} candidate(s) from the document: "
          + ", ".join(f"{c['candidate_id']}={c['status']}" for c in result))
    return result
