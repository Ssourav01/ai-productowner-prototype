"""Cross-stage validation of the whole analysis.

A well-formed JSON structure is NOT enough. This module checks that the stages agree with each other:
requirements <-> impact assessments <-> dependency analysis <-> missing stories <-> story proposals.

Status:
  VALIDATION_FAILED            at least one inconsistency or unsupported claim (is_valid = False)
  NEEDS_PRODUCT_OWNER_REVIEW   internally consistent, but open questions / review items remain (is_valid = True)
  COMPLETED                    consistent and nothing needs Product Owner clarification
"""
from constants import (ACCEPTANCE_CRITERION, ASSUMPTION, CHANGE_REQUEST, CLASSIFICATIONS, DEP_ADDED, DEP_CONDITIONAL,
                       DEP_REMOVED, DEP_UNCHANGED, DEPENDENCY_EVIDENCE_ORIGINS, DEPENDENCY_ONLY,
                       FUNCTIONAL_CLASSIFICATIONS, IMPACT_EVIDENCE_ORIGINS, NO_CHANGE, OPEN_QUESTION,
                       REQUIREMENT_ORIGINS, REVIEW_REQUIRED, SEVERITY, STATUS_COMPLETED, STATUS_REVIEW,
                       STATUS_VALIDATION_FAILED, UNCERTAIN, UNRESOLVED_ORIGINS)
from dependency_graph import find_cycles, find_reverse_duplicates
from text_utils import normalize_text


def _is_epic(issue):
    return str(issue.get("issue_type", "")).strip().lower() == "epic"


def validate_analysis(requirements, jira_issues, change_analysis, dependency_analysis, new_dependencies,
                      missing_stories, story_proposals):
    details, warnings, review, checks = [], [], [], []

    def err(code, message):
        details.append({"code": code, "message": message})

    def ran(name):
        checks.append(name)

    issues = {i["issue_key"]: i for i in jira_issues if i.get("issue_key")}
    stories = {k for k, v in issues.items() if not _is_epic(v)}
    reqs = {}
    # ---- 1. requirements -----------------------------------------------------------------
    ran("requirements")
    for r in requirements:
        if r.get("requirement_id") in reqs:
            err("REQ_DUPLICATE_ID", f"Requirement ID {r.get('requirement_id')} is not unique.")
        reqs[r.get("requirement_id")] = r
        if r.get("origin") not in REQUIREMENT_ORIGINS:
            err("REQ_BAD_ORIGIN", f"{r.get('requirement_id')} has an invalid origin {r.get('origin')!r}.")
        if not r.get("source_text"):
            err("REQ_NO_SOURCE_TEXT", f"{r.get('requirement_id')} has no source text.")
    for r in requirements:
        parent = r.get("parent_requirement_id")
        if parent and parent not in reqs:
            err("REQ_UNKNOWN_PARENT", f"{r['requirement_id']} references unknown parent {parent}.")
        if r.get("origin") == ACCEPTANCE_CRITERION and not parent:
            err("AC_WITHOUT_PARENT", f"Acceptance criterion {r['requirement_id']} is not linked to a parent requirement.")
        if r.get("origin") == CHANGE_REQUEST and not r.get("parent_change_request"):
            err("CR_WITHOUT_ID", f"Change request {r['requirement_id']} has no change request id.")
    change_requests = [r for r in requirements if r.get("origin") == CHANGE_REQUEST]
    if not change_requests:
        err("NO_CHANGE_REQUESTS", "No change request was extracted.")
    for r in requirements:
        if r.get("possible_duplicate_of"):
            review.append(f"{r['requirement_id']} overlaps with {[d['requirement_id'] for d in r['possible_duplicate_of']]}.")

    # ---- 2. impact assessments -------------------------------------------------------------
    ran("impact_assessments")
    assessments = change_analysis.get("assessments", [])
    cr_ids = {r["parent_change_request"] for r in change_requests}
    seen = set()
    for a in assessments:
        pair = (a.get("issue_key"), a.get("change_request_id"))
        if pair in seen:
            err("ASSESSMENT_DUPLICATE", f"Duplicate assessment for {pair}.")
        seen.add(pair)
        if a.get("issue_key") not in stories:
            err("ASSESSMENT_UNKNOWN_ISSUE", f"Assessment references unknown or Epic issue {a.get('issue_key')}.")
        if a.get("classification") not in CLASSIFICATIONS:
            err("ASSESSMENT_BAD_CLASSIFICATION", f"{a.get('assessment_id')} has invalid classification.")
            continue
        base = reqs.get(a.get("requirement_id"))
        if base is None:
            err("ASSESSMENT_UNKNOWN_REQUIREMENT", f"{a.get('assessment_id')} cites unknown requirement {a.get('requirement_id')}.")
        elif base["origin"] not in IMPACT_EVIDENCE_ORIGINS:
            err("ASSESSMENT_UNCONFIRMED_BASIS", f"{a.get('assessment_id')} is based on {base['origin']}, "
                                                "which cannot justify a story change.")
        for sid in a.get("supporting_requirement_ids", []):
            if sid not in reqs:
                err("ASSESSMENT_UNKNOWN_SUPPORT", f"{a.get('assessment_id')} cites unknown requirement {sid}.")
        evidence_ok = bool(a.get("requirement_evidence", {}).get("quote")) and bool(
            a.get("story_responsibility_evidence", {}).get("quote"))
        if not evidence_ok:
            err("ASSESSMENT_NO_EVIDENCE", f"{a.get('assessment_id')} lacks requirement or story evidence.")
        evidence = a.get("requirement_evidence", {})
        quote, cited = evidence.get("quote", ""), reqs.get(evidence.get("requirement_id"))
        if cited is None:
            err("ASSESSMENT_EVIDENCE_UNKNOWN_REQUIREMENT", f"{a.get('assessment_id')}: evidence cites unknown requirement {evidence.get('requirement_id')}.")
        elif cited["origin"] not in DEPENDENCY_EVIDENCE_ORIGINS:
            err("ASSESSMENT_EVIDENCE_UNCONFIRMED", f"{a.get('assessment_id')}: evidence rests on {cited['origin']}.")
        elif quote and normalize_text(quote) not in normalize_text(cited["source_text"]):
            err("ASSESSMENT_EVIDENCE_NOT_IN_REQUIREMENT", f"{a.get('assessment_id')}: evidence quote is not part of {cited['requirement_id']}.")
        if a.get("model_disagreement") and a.get("llm_classification") in FUNCTIONAL_CLASSIFICATIONS \
                and a["classification"] not in FUNCTIONAL_CLASSIFICATIONS:
            warnings.append(f"{a['assessment_id']}: the model suggested {a['llm_classification']} but the document's "
                            f"structure does not support it; recorded, no proposal made.")
        role, cls = a.get("structural_role"), a["classification"]
        if role == "DEPENDENT_CHANGED" and cls in (NO_CHANGE, DEPENDENCY_ONLY):
            err("CONTRADICTION_DEPENDENT_UNAFFECTED", f"{a['assessment_id']}: the document changes this story's dependency "
                                                      f"but it is classified {cls}.")
        if role == "PREREQUISITE_CHANGED" and cls in FUNCTIONAL_CLASSIFICATIONS:
            err("CONTRADICTION_PREREQUISITE_FUNCTIONAL", f"{a['assessment_id']}: a prerequisite-only story is classified "
                                                         "as functionally changed.")
        if cls == DEPENDENCY_ONLY and a.get("recommended_change", "").lower().startswith("update the story"):
            err("CONTRADICTION_DEPENDENCY_ONLY_WITH_UPDATE", f"{a['assessment_id']}: dependency-only impact carries a functional change.")
        if (a.get("confidence") or 0) < 0.5 and cls in FUNCTIONAL_CLASSIFICATIONS:
            review.append(f"{a['assessment_id']} has low confidence ({a.get('confidence')}).")
    expected = {(s, c) for s in stories for c in cr_ids}
    missing = sorted(expected - seen)
    if missing:
        err("ASSESSMENT_INCOMPLETE", f"Missing assessments for story/change-request pairs: {missing}")

    impacts = change_analysis.get("impacts", [])
    impact_keys = [i.get("issue_key") for i in impacts]
    if len(impact_keys) != len(set(impact_keys)):
        err("IMPACT_DUPLICATE", "Impact analysis contains duplicate issue keys.")
    if stories - set(impact_keys):
        err("IMPACT_MISSING_STORY", f"No impact result for: {sorted(stories - set(impact_keys))}")
    for impact in impacts:
        subs = impact.get("assessments", [])
        if subs:
            top = max(subs, key=lambda a: SEVERITY[a["classification"]])
            if SEVERITY[top["classification"]] != SEVERITY.get(impact["classification"], -1):
                err("IMPACT_AGGREGATION_MISMATCH", f"{impact['issue_key']}: classification {impact['classification']} "
                                                   f"does not match its assessments ({top['classification']}).")
        for rid in impact.get("related_requirements", []):
            if rid not in reqs:
                err("IMPACT_UNKNOWN_REQUIREMENT", f"{impact['issue_key']} references unknown requirement {rid}.")
        if impact["classification"] in (REVIEW_REQUIRED, UNCERTAIN):
            review.append(f"{impact['issue_key']} requires Product Owner review ({impact['classification']}).")

    # ---- 3. dependencies -------------------------------------------------------------------
    ran("dependencies")
    changes = dependency_analysis.get("changes") or {}
    baseline = {(e["dependent"], e["prerequisite"]) for e in dependency_analysis.get("existing_dependency_edges", [])}
    candidates = {c["candidate_id"] for c in missing_stories}
    proposals = (changes.get("proposed_new_dependencies", []) + changes.get("proposed_conditional_dependencies", [])
                 + changes.get("proposed_removed_dependencies", []))
    for record in new_dependencies:
        if record.get("change_type") == DEP_UNCHANGED:
            err("UNCHANGED_IN_NEW_DEPENDENCIES", f"Unchanged baseline dependency {record.get('name')} is listed as a dependency change.")
    for record in changes.get("proposed_new_dependencies", []):
        if record.get("baseline_edge_exists") or (record["dependent"], record["prerequisite"]) in baseline:
            err("EXISTING_EDGE_REPORTED_AS_NEW", f"{record['name']} already exists in Jira but is reported as new.")
    seen_edges = set()
    for record in proposals:
        edge = (record["dependent"], record["prerequisite"])
        label = record["name"]
        if edge in seen_edges:
            err("DEPENDENCY_DUPLICATE", f"Duplicate dependency proposal {label}.")
        seen_edges.add(edge)
        if record.get("direction") != "DEPENDENT_DEPENDS_ON_PREREQUISITE":
            err("DEPENDENCY_DIRECTION", f"{label} has no consistent direction marker.")
        for end, kind in ((record["dependent"], record["dependent_kind"]), (record["prerequisite"], record["prerequisite_kind"])):
            if kind == "ISSUE" and end not in stories:
                err("DEPENDENCY_UNKNOWN_ENDPOINT", f"{label}: {end} is not a known non-Epic Jira issue.")
            if kind == "CANDIDATE" and end not in candidates:
                err("DEPENDENCY_UNDECLARED_CANDIDATE", f"{label}: candidate {end} is not a declared story candidate.")
        if (record["prerequisite"], record["dependent"]) in baseline and edge not in baseline:
            err("DEPENDENCY_REVERSES_BASELINE", f"{label} reverses an existing Jira dependency.")
        if not record.get("evidence"):
            err("DEPENDENCY_NO_EVIDENCE", f"{label} has no requirement evidence.")
        for ev in record.get("evidence", []):
            req = reqs.get(ev.get("requirement_id"))
            if req is None:
                err("DEPENDENCY_UNKNOWN_REQUIREMENT", f"{label} cites unknown requirement {ev.get('requirement_id')}.")
            elif req["origin"] in UNRESOLVED_ORIGINS:
                err("UNRESOLVED_AS_EVIDENCE", f"{label} relies on unresolved {req['origin']} {req['requirement_id']}.")
            elif req["origin"] not in DEPENDENCY_EVIDENCE_ORIGINS:
                err("DEPENDENCY_WEAK_EVIDENCE", f"{label} relies on {req['origin']} {req['requirement_id']}.")
            elif normalize_text(ev.get("text", "")) not in normalize_text(req["source_text"]):
                err("DEPENDENCY_EVIDENCE_MISMATCH", f"{label}: evidence text is not part of {req['requirement_id']}.")
        if record["change_type"] == DEP_CONDITIONAL and not record.get("condition"):
            err("CONDITIONAL_WITHOUT_CONDITION", f"{label} is conditional but stores no condition.")
        if record["change_type"] in (DEP_CONDITIONAL, DEP_REMOVED) and edge not in baseline:
            err("CHANGE_WITHOUT_BASELINE_EDGE", f"{label} changes a dependency that is not in Jira.")
        if record["change_type"] == DEP_ADDED and record.get("blocking_open_questions"):
            review.append(f"{label}: waits on unresolved question(s) {record['blocking_open_questions']}.")
    if find_reverse_duplicates([{"dependent": d, "prerequisite": p} for d, p in seen_edges]):
        err("DEPENDENCY_REVERSE_DUPLICATE", "Proposed dependencies contain a reverse duplicate pair.")
    cycle_edges = [{"dependent": d, "prerequisite": p} for d, p in baseline | {
        e for e in seen_edges if not any(r["change_type"] == DEP_REMOVED and (r["dependent"], r["prerequisite"]) == e
                                          for r in proposals)}]
    cycles = find_cycles(cycle_edges)
    if cycles:
        err("DEPENDENCY_CYCLE", f"Dependency cycle(s) detected: {cycles}")
    graph_validation = dependency_analysis.get("graph_validation", {})
    if graph_validation and not graph_validation.get("is_valid", True):
        warnings.append("The existing Jira dependency graph has validation findings; review before approval.")
    for item in changes.get("awaiting_clarification", []):
        review.append(f"Dependency {item['name']} awaits clarification ({item.get('status_note')}).")
    for item in changes.get("baseline_document_mismatches", []):
        warnings.append(f"Document and Jira baseline differ: {item['edge']} ({item['issue']}).")
    warnings.extend(changes.get("warnings", []))
    if changes.get("rejected_proposals"):
        warnings.append(f"{len(changes['rejected_proposals'])} model-suggested dependency proposal(s) were rejected by validation.")

    # ---- 4. missing stories ----------------------------------------------------------------
    ran("missing_stories")
    ids = [c["candidate_id"] for c in missing_stories]
    if len(ids) != len(set(ids)):
        err("CANDIDATE_DUPLICATE", "Duplicate story candidates.")
    summaries = {normalize_text(i.get("summary", "")) for i in issues.values()}
    for c in missing_stories:
        for rid in c.get("related_requirements", []):
            if rid not in reqs:
                err("CANDIDATE_UNKNOWN_REQUIREMENT", f"Candidate {c['candidate_id']} references unknown {rid}.")
        if c.get("creates_new_story") and (c.get("overlapping_issue_keys") or normalize_text(c["title"]) in summaries):
            err("NEW_STORY_DUPLICATES_EXISTING", f"Candidate {c['candidate_id']} duplicates an existing story.")
        if c.get("creates_new_story") and c.get("blocking_open_questions"):
            err("UNRESOLVED_BECAME_CONFIRMED_STORY", f"Candidate {c['candidate_id']} has unresolved boundary questions.")
        if not c.get("creates_new_story"):
            review.append(f"Candidate {c['candidate_id']} is {c['status']} and needs a Product Owner decision.")

    # ---- 5. proposals ----------------------------------------------------------------------
    ran("story_proposals")
    if not isinstance(story_proposals, dict):
        err("PROPOSALS_NOT_DICT", "Story proposals must be a dictionary.")
        story_proposals = {}
    updates = story_proposals.get("updated_stories", [])
    blocked = story_proposals.get("blocked_proposals", [])
    update_keys = [u.get("issue_key") for u in updates]
    if len(update_keys) != len(set(update_keys)):
        err("PROPOSAL_DUPLICATE_UPDATE", "Multiple update proposals exist for the same Jira issue.")
    blocked_keys = {b.get("issue_key") for b in blocked}
    cls_by_key = {i["issue_key"]: i["classification"] for i in impacts}
    for key, cls in cls_by_key.items():
        if cls in FUNCTIONAL_CLASSIFICATIONS and key not in update_keys and key not in blocked_keys:
            err("FUNCTIONAL_IMPACT_WITHOUT_PROPOSAL", f"{key} is functionally affected but has neither an update proposal nor a blocker.")
        if cls in (REVIEW_REQUIRED, UNCERTAIN) and key not in blocked_keys:
            err("REVIEW_IMPACT_WITHOUT_BLOCKER", f"{key} requires review but has no explicit blocker.")
    for u in updates:
        key = u.get("issue_key")
        if key not in stories:
            err("PROPOSAL_UNKNOWN_ISSUE", f"Update proposal references unknown issue {key}.")
            continue
        if cls_by_key.get(key) not in FUNCTIONAL_CLASSIFICATIONS:
            err("PROPOSAL_FOR_NON_FUNCTIONAL_IMPACT", f"{key} has an update proposal but classification {cls_by_key.get(key)}.")
        patch = u.get("description_patch", {})
        existing = issues[key].get("description", "") or ""
        if not patch.get("existing_description_preserved") or not (u.get("proposed_description", "").startswith(existing)):
            err("PROPOSAL_OVERWRITES_DESCRIPTION", f"{key}: the proposal would overwrite the existing Jira description.")
        refs = u.get("related_requirements", [])
        if not refs or any(r not in reqs for r in refs):
            err("PROPOSAL_BAD_REQUIREMENT_REFS", f"{key}: proposal has missing or unknown requirement references.")
        elif not any(reqs[r]["origin"] == CHANGE_REQUEST for r in refs):
            err("PROPOSAL_NO_CHANGE_REQUEST_BASIS", f"{key}: proposal does not cite a change request.")
        if u.get("jira_write_performed"):
            err("JIRA_WRITE_FLAG", f"{key}: proposal claims a Jira write.")
        if u.get("unresolved_questions"):
            review.append(f"{key}: proposal has {len(u['unresolved_questions'])} unresolved question(s).")
    for n in story_proposals.get("new_stories", []):
        cand = next((c for c in missing_stories if c["candidate_id"] == n.get("candidate_id")), None)
        if cand is None or not cand.get("creates_new_story"):
            err("NEW_STORY_NOT_CONFIRMED_CANDIDATE", f"New story {n.get('candidate_id')} is not a confirmed candidate.")
        elif normalize_text(n.get("proposed_summary", "")) in summaries:
            err("NEW_STORY_DUPLICATES_EXISTING", f"New story {n.get('candidate_id')} duplicates an existing summary.")
    if any(r.get("jira_write_performed") for r in proposals):
        err("JIRA_WRITE_FLAG", "A dependency proposal claims a Jira write.")

    errors = [d["message"] for d in details]
    review = list(dict.fromkeys(review))
    open_items = [r for r in requirements if r.get("origin") in (OPEN_QUESTION, ASSUMPTION)]
    if open_items:
        review.append(f"{len(open_items)} open question(s)/assumption(s) are unresolved.")
    status = STATUS_VALIDATION_FAILED if errors else (STATUS_REVIEW if review else STATUS_COMPLETED)
    return {"is_valid": not errors, "status": status, "errors": errors, "error_details": details,
            "warnings": warnings, "review_items": review, "checks_run": checks}
