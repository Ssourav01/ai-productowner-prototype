"""Semantic impact analysis: which existing stories must change because of which change request?

Design
------
* Every (existing story x change request) pair is assessed separately. A 7B local
  model is far more reliable on one focused comparison than on a whole project.
* The LLM is an analytical assistant, not the source of truth. Its answer is
  reconciled with deterministic evidence:
    - the document's own dependency statements (who is the dependent story of a
      changed dependency, who is merely a prerequisite),
    - verbatim quote verification against the requirement and the Jira text,
    - open questions that put a story boundary in doubt.
* A clearly relevant story can therefore never silently end up as "unaffected".
* Uncertainty is kept (UNCERTAIN / REVIEW_REQUIRED) instead of being collapsed
  into "not affected".

analyze_semantic_relevance() returns a flat list of assessments (one per story and
change request); change_detector.detect_changes() aggregates them per story.
"""
import json

import llm_service
from constants import (ACCEPTANCE_CRITERION, ASSUMPTION, CHANGE_REQUEST, CLASSIFICATIONS, DEPENDENCY_CONSTRAINT,
                       DEPENDENCY_ONLY, DIRECT, FUNCTIONAL_CLASSIFICATIONS, INDIRECT, NO_CHANGE, OPEN_QUESTION,
                       REVIEW_REQUIRED, REVIEW_STATUS, UNCERTAIN)
from dependency_statements import extract_dependency_statements, structural_roles
from json_utils import parse_json_object
from llm_service import LLMUnavailableError
from story_alias_resolver import build_alias_map, find_boundary_questions
from text_utils import best_sentences, containment, quote_in_text, tokenize

BATCH_SIZE = 1  # retained for backward compatibility; each story/change-request pair is assessed alone
MAX_ATTEMPTS = 1

LEGACY_NAMES = {"DIRECT": DIRECT, "INDIRECT": INDIRECT, "NOT_AFFECTED": NO_CHANGE, "NO_CHANGE": NO_CHANGE,
                "FUNCTIONAL_CHANGE": DIRECT, "NO_FUNCTIONAL_IMPACT": NO_CHANGE}


def _is_epic(issue: dict) -> bool:
    return str(issue.get("issue_type", "")).strip().lower() == "epic"


# ---------------------------------------------------------------------------
# Context assembly
# ---------------------------------------------------------------------------

def build_change_request_contexts(requirements: list) -> list:
    """One context per change request: statement, child acceptance criteria, dependency constraints."""
    contexts = []
    for statement in (r for r in requirements if r.get("origin") == CHANGE_REQUEST):
        cr_id = statement.get("parent_change_request") or statement["requirement_id"]
        children = [r for r in requirements if r.get("parent_requirement_id") == statement["requirement_id"]
                    and r.get("origin") == ACCEPTANCE_CRITERION]
        dependency = [r for r in requirements if r.get("origin") == DEPENDENCY_CONSTRAINT
                      and r.get("parent_change_request") == cr_id]
        unresolved = [r for r in requirements if r.get("origin") in (OPEN_QUESTION, ASSUMPTION)
                      and (r.get("parent_change_request") == cr_id or cr_id in (r.get("related_change_requests") or []))]
        text = "\n".join([statement.get("change_from_current_behaviour", ""), statement["source_text"]]
                         + [c["source_text"] for c in children] + [d["source_text"] for d in dependency])
        contexts.append({"change_request_id": cr_id, "title": statement.get("change_request_title", ""),
                         "statement": statement, "acceptance_criteria": children,
                         "dependency_constraints": dependency, "unresolved": unresolved,
                         "behaviour_text": "\n".join([statement["source_text"]] + [c["source_text"] for c in children]),
                         "evidence_text": text})
    return contexts


def _story_text(issue: dict) -> str:
    return f"{issue.get('summary', '')}\n{issue.get('description', '')}".strip()


# ---------------------------------------------------------------------------
# LLM interaction
# ---------------------------------------------------------------------------

def build_pair_prompt(cr: dict, issue: dict) -> str:
    supporting = [{"requirement_id": r["requirement_id"], "text": r["source_text"]}
                  for r in cr["acceptance_criteria"] + cr["dependency_constraints"]]
    unresolved = [{"requirement_id": r["requirement_id"], "text": r["source_text"]} for r in cr["unresolved"]]
    return f"""You are a senior requirements change-impact analyst.
Decide whether ONE existing Jira story must change because of ONE change request.

TARGET_STORY_KEY: {issue['issue_key']}
CHANGE_REQUEST_ID: {cr['change_request_id']}

CHANGE REQUEST STATEMENT ({cr['statement']['requirement_id']}):
{cr['statement']['source_text']}

CURRENT BEHAVIOUR BEFORE THE CHANGE (as stated in the document):
{cr['statement'].get('change_from_current_behaviour') or 'not stated'}

EXPECTED BEHAVIOUR / ACCEPTANCE CRITERIA / DEPENDENCY STATEMENTS (confirmed, part of the change request):
{json.dumps(supporting, indent=2, ensure_ascii=False)}

UNRESOLVED (open questions and assumptions: NOT confirmed facts, never use them as the reason for a change):
{json.dumps(unresolved, indent=2, ensure_ascii=False)}

EXISTING JIRA STORY {issue['issue_key']}:
Summary: {issue.get('summary', '')}
Description: {issue.get('description', '') or 'no description'}

HOW TO DECIDE
- Compare the change request with the RESPONSIBILITY of this story (what it is meant to do).
  The story description does NOT have to contain the new behaviour already: the purpose of this
  analysis is to find out what must change.
- DIRECT_FUNCTIONAL_CHANGE: the changed behaviour belongs to this story's own responsibility
  (e.g. the story performs the decision, assessment, assignment or verification that the change alters,
  or must now enforce a new condition, gate, path or output).
- INDIRECT_FUNCTIONAL_CHANGE: the story's own interface or expected output must change because of a
  change elsewhere.
- DEPENDENCY_ONLY: the story only supplies a prerequisite result to another story that changes.
- NO_FUNCTIONAL_CHANGE: nothing in the change request alters this story.
- UNCERTAIN: the available information is insufficient.
- REVIEW_REQUIRED: relevant, but a Product Owner decision is needed.
- Do not decide from keyword similarity alone. Do not invent requirements or story content.

Return JSON only:
{{"classification": "one of {sorted(CLASSIFICATIONS)}",
  "related_requirement_ids": ["IDs from the change request statement or its criteria"],
  "requirement_quote": "exact words copied from the change request text above",
  "story_quote": "exact words copied from the story responsibility above, or NOT_SPECIFIED",
  "current_behaviour": "what the story currently covers",
  "required_behaviour": "what the change request requires",
  "gap": "the difference, or why there is none",
  "recommended_change": "the change needed in this story, or why none",
  "explanation": "why this classification",
  "uncertainty": "what is unclear, or none",
  "confidence": 0.0}}"""


def _validate_llm_item(item: dict, valid_ids: set) -> dict:
    if not isinstance(item, dict):
        raise ValueError("The response is not a JSON object.")
    raw = str(item.get("classification", "")).strip().upper()
    classification = LEGACY_NAMES.get(raw, raw)
    if classification not in CLASSIFICATIONS:
        raise ValueError(f"Invalid classification: {item.get('classification')!r}.")
    ids = item.get("related_requirement_ids", [])
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise ValueError("related_requirement_ids must be a list of strings.")
    confidence = item.get("confidence", 0.5)
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise ValueError("confidence must be a number between 0 and 1.")
    for field in ("explanation", "gap", "current_behaviour", "required_behaviour", "recommended_change"):
        if field in item and not isinstance(item[field], str):
            raise ValueError(f"{field} must be text.")
    return {"classification": classification,
            "related_requirement_ids": [i for i in ids if i in valid_ids],
            "requirement_quote": str(item.get("requirement_quote") or ""),
            "story_quote": str(item.get("story_quote") or ""),
            "current_behaviour": str(item.get("current_behaviour") or ""),
            "required_behaviour": str(item.get("required_behaviour") or ""),
            "gap": str(item.get("gap") or ""), "recommended_change": str(item.get("recommended_change") or ""),
            "explanation": str(item.get("explanation") or ""), "uncertainty": str(item.get("uncertainty") or ""),
            "confidence": float(confidence)}


def _ask_llm(cr: dict, issue: dict, valid_ids: set):
    """Return (validated_item | None, error_message | None). LLMUnavailableError propagates."""
    prompt, error = build_pair_prompt(cr, issue), None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        attempt_prompt = prompt if error is None else (
            prompt + f"\n\nYOUR PREVIOUS ANSWER WAS REJECTED: {error}\nReturn corrected JSON only.")
        response = llm_service.generate_response(attempt_prompt, json_mode=True)
        try:
            return _validate_llm_item(parse_json_object(response), valid_ids), None
        except ValueError as exc:
            error = str(exc)
            print(f"  {issue['issue_key']} / {cr['change_request_id']}: attempt {attempt} rejected: {error}")
    return None, error


# ---------------------------------------------------------------------------
# Deterministic reconciliation (pure function, unit-tested)
# ---------------------------------------------------------------------------

DISAGREEMENT_SOURCES = {"STRUCTURAL_DISAGREEMENT", "UNCORROBORATED_MODEL_CLAIM_DISCARDED"}


def reconcile_classification(llm_class, role, evidence_ok, shares_vocabulary, title_overlap_high, boundary,
                             cr_has_structure=False):
    """Combine the LLM answer with structural evidence from the document.

    Returns (classification, source, reasons).

    role              None or a role from dependency_statements.structural_roles
    cr_has_structure  True when the document states explicit dependency changes for this change request. In that
                      case the document itself tells which stories change; a story it never mentions cannot be
                      promoted to a functional change by the model alone (the claim is discarded but recorded).
    """
    reasons, source = [], "LLM"
    functional = llm_class in FUNCTIONAL_CLASSIFICATIONS

    if role == "DEPENDENT_CHANGED":
        if functional:
            final, source = llm_class, "LLM_CORROBORATED_BY_DOCUMENT_STRUCTURE"
        elif shares_vocabulary:
            final, source = DIRECT, "STRUCTURAL_OVERRIDE"
            reasons.append(f"The model answered {llm_class or 'nothing'}, but the document changes a dependency "
                           "of this story and the change request describes behaviour in this story's domain.")
        else:
            final, source = REVIEW_REQUIRED, "STRUCTURAL_CONFLICT"
            reasons.append("The document changes a dependency of this story but no shared responsibility "
                           "vocabulary could be verified.")
    elif role == "PREREQUISITE_CHANGED":
        if functional:
            final, source = DEPENDENCY_ONLY, "STRUCTURAL_DISAGREEMENT"
            reasons.append("The model proposed a functional change, but the document describes this story only "
                           "as a prerequisite of a changed dependency; treated as dependency-only.")
        elif llm_class == REVIEW_REQUIRED:
            final = REVIEW_REQUIRED
        else:
            final, source = DEPENDENCY_ONLY, "STRUCTURAL"
    elif role == "UNCHANGED_PARTICIPANT":
        if functional:
            final, source = NO_CHANGE, "STRUCTURAL_DISAGREEMENT"
            reasons.append("The model proposed a functional change, but the document states that this story's "
                           "dependency relationship is unchanged; the claim is recorded, not applied.")
        elif llm_class in (REVIEW_REQUIRED, UNCERTAIN):
            final = llm_class
        else:
            final, source = NO_CHANGE, "STRUCTURAL"
    else:
        if llm_class is None:
            final, source = UNCERTAIN, "LLM_UNAVAILABLE"
        elif functional and cr_has_structure:
            final, source = NO_CHANGE, "UNCORROBORATED_MODEL_CLAIM_DISCARDED"
            reasons.append("The model proposed a functional change, but the document names the stories affected by "
                           "this change request and does not name this one; the claim is recorded, not applied.")
        elif functional:
            if evidence_ok and shares_vocabulary:
                final = llm_class
                reasons.append("Functional impact is supported by the model and verified quotes only; the document "
                               "contains no explicit dependency statement for this change request.")
            else:
                final, source = REVIEW_REQUIRED, "EVIDENCE_NOT_VERIFIED"
                reasons.append("The model proposed a functional change but its evidence could not be verified "
                               "against the requirement and story text.")
        elif llm_class == NO_CHANGE and title_overlap_high:
            final, source = REVIEW_REQUIRED, "CONSISTENCY_CHECK"
            reasons.append("The story's subject matter appears in the change request, so 'no change' cannot be "
                           "accepted without review.")
        else:
            final = llm_class

    if boundary and final in (NO_CHANGE, DEPENDENCY_ONLY, UNCERTAIN):
        final, source = REVIEW_REQUIRED, "OPEN_QUESTION_BOUNDARY"
        reasons.insert(0, "An open question asks whether a proposed capability belongs to this story or is separate.")
    return final, source, reasons


def _locate_quote(quote: str, cr: dict):
    """The single requirement record of this change request that contains the quote verbatim, else None."""
    records = [cr["statement"]] + cr["acceptance_criteria"] + cr["dependency_constraints"]
    hits = [r for r in records if quote_in_text(quote, r["source_text"])]
    return hits[0] if len(hits) == 1 else None


# ---------------------------------------------------------------------------
# Assessment assembly
# ---------------------------------------------------------------------------

def _assess_pair(cr: dict, issue: dict, role, boundary_ids: list, valid_ids: set, statements_for_story: list,
                 cr_has_structure: bool = False) -> dict:
    story_text = _story_text(issue)
    llm, error = _ask_llm(cr, issue, valid_ids)
    llm_class = llm["classification"] if llm else None

    located = _locate_quote(llm["requirement_quote"], cr) if llm else None
    req_quote_ok = located is not None
    story_quote = (llm or {}).get("story_quote", "")
    story_quote_ok = quote_in_text(story_quote, story_text)
    shares_vocab = len(tokenize(story_text) & tokenize(cr["behaviour_text"])) >= 2
    title_overlap_high = containment(issue.get("summary", ""), cr["behaviour_text"]) >= 0.6

    classification, source, reasons = reconcile_classification(
        llm_class, role, req_quote_ok and (story_quote_ok or story_quote.strip().upper() == "NOT_SPECIFIED"),
        shares_vocab, title_overlap_high, bool(boundary_ids), cr_has_structure)

    # Evidence is always real text: a verified model quote, otherwise deterministic fall-backs.
    if req_quote_ok:
        requirement_evidence = {"requirement_id": located["requirement_id"], "quote": llm["requirement_quote"],
                                "verified": True, "basis": "MODEL_QUOTE_VERIFIED"}
    else:
        requirement_evidence = {"requirement_id": cr["statement"]["requirement_id"],
                                "quote": cr["statement"]["source_text"], "verified": True,
                                "basis": "CHANGE_REQUEST_STATEMENT"}
    dependency_evidence, seen_ids = [], set()
    for statement in statements_for_story:
        for ev in statement["evidence"]:
            if ev["requirement_id"] not in seen_ids and len(dependency_evidence) < 3:
                seen_ids.add(ev["requirement_id"])
                dependency_evidence.append({"requirement_id": ev["requirement_id"], "text": ev["text"]})
    if story_quote_ok:
        responsibility = {"quote": story_quote, "source": "JIRA_TEXT", "verified": True}
    else:
        sentences = best_sentences(story_text, cr["behaviour_text"], 2) or [issue.get("summary", "")]
        responsibility = {"quote": " ".join(sentences), "source": "JIRA_TEXT_BEST_MATCH", "verified": False,
                          "note": "Real Jira text selected by overlap with the change request; the model did not "
                                  "supply a verifiable quote."}

    functional = classification in FUNCTIONAL_CLASSIFICATIONS
    # The model's self-reported confidence is not calibrated: it is capped and never reported as certainty.
    confidence = min((llm or {}).get("confidence", 0.3 if llm is None else 0.5), 0.9)
    if source in {"STRUCTURAL_OVERRIDE", "STRUCTURAL_CONFLICT", "EVIDENCE_NOT_VERIFIED", "CONSISTENCY_CHECK",
                  "OPEN_QUESTION_BOUNDARY"}:
        confidence = min(confidence, 0.6)
    elif functional and role is None:
        confidence = min(confidence, 0.7)
    if llm is None:
        confidence = 0.3
        reasons.append(f"The model response could not be validated: {error}")

    if functional:
        required_behaviour = (llm or {}).get("required_behaviour") or cr["statement"]["source_text"]
        recommended = (llm or {}).get("recommended_change") if llm_class in FUNCTIONAL_CLASSIFICATIONS else ""
        recommended = recommended or ("Update the story so that it satisfies: " + cr["statement"]["source_text"])
        explanation = (llm or {}).get("explanation") if llm_class in FUNCTIONAL_CLASSIFICATIONS else ""
        explanation = explanation or (
            f"{issue['issue_key']} is the dependent story of a dependency changed by {cr['change_request_id']} and "
            "the change request describes behaviour within its responsibility.")
    elif classification == DEPENDENCY_ONLY:
        required_behaviour = "The story's existing output is consumed as a prerequisite by another changed story."
        recommended = "No functional change to this story; the dependency is handled in dependency analysis."
        explanation = (f"{cr['change_request_id']} changes a dependency in which {issue['issue_key']} is only the "
                       "prerequisite.")
    elif classification == NO_CHANGE:
        required_behaviour = (llm or {}).get("required_behaviour") or "No change to this story is required."
        recommended = "No change justified by the available evidence."
        explanation = (llm or {}).get("explanation") or "The change request does not alter this story's responsibility."
        if source in DISAGREEMENT_SOURCES:
            explanation = reasons[0]
    else:
        required_behaviour = (llm or {}).get("required_behaviour") or cr["statement"]["source_text"]
        recommended = "Product Owner clarification required before any change is proposed."
        explanation = "; ".join(reasons) or (llm or {}).get("explanation") or "Impact could not be established."

    needs_review = (functional or classification in {REVIEW_REQUIRED, UNCERTAIN, DEPENDENCY_ONLY}
                    or (bool(reasons) and source not in DISAGREEMENT_SOURCES) or bool(boundary_ids))
    model_disagreement = llm_class is not None and llm_class != classification
    model_suggestion = None
    if model_disagreement:
        model_suggestion = {"classification": llm_class, "explanation": (llm or {}).get("explanation", ""),
                            "recommended_change": (llm or {}).get("recommended_change", "")}
    uncertainty = (llm or {}).get("uncertainty", "")
    if boundary_ids:
        uncertainty = (uncertainty + " " if uncertainty and uncertainty.lower() != "none" else "") + \
            "Open question(s) " + ", ".join(boundary_ids) + " leave the story boundary unresolved."
    if functional and cr["unresolved"]:
        uncertainty = (uncertainty + " " if uncertainty and uncertainty.lower() != "none" else "") + \
            "Unresolved: " + ", ".join(r["requirement_id"] for r in cr["unresolved"]) + "."

    return {
        "assessment_id": f"{issue['issue_key']}/{cr['change_request_id']}",
        "issue_key": issue["issue_key"], "issue_summary": issue.get("summary", ""),
        "change_request_id": cr["change_request_id"], "parent_change_request": cr["change_request_id"],
        "requirement_id": cr["statement"]["requirement_id"],
        "supporting_requirement_ids": [r["requirement_id"] for r in cr["acceptance_criteria"]
                                       + cr["dependency_constraints"]],
        "classification": classification, "classification_source": source,
        "llm_classification": llm_class, "structural_role": role,
        "requirement_evidence": requirement_evidence, "dependency_evidence": dependency_evidence,
        "story_responsibility_evidence": responsibility,
        "current_behaviour": (llm or {}).get("current_behaviour") or responsibility["quote"],
        "required_behaviour": required_behaviour,
        "gap": (llm or {}).get("gap") or "", "recommended_change": recommended, "explanation": explanation,
        "reasons": reasons, "confidence": round(float(confidence), 2), "uncertainty": uncertainty.strip(),
        "needs_review": needs_review, "blocking_open_questions": boundary_ids,
        "model_disagreement": model_disagreement, "model_suggestion": model_suggestion,
        "review_status": REVIEW_STATUS if needs_review else "NO_REVIEW_FLAGGED",
    }


def analyze_semantic_relevance(requirements: list, jira_issues: list, batch_size: int = BATCH_SIZE,
                               alias_map: dict = None, progress_callback=None) -> list:
    """Assess every non-Epic Jira issue against every change request.

    Raises LLMUnavailableError when the local model cannot be reached (the pipeline then reports
    ANALYSIS_FAILED instead of producing a misleading result).
    """
    if not requirements:
        raise ValueError("No requirements were provided.")
    if not jira_issues:
        raise ValueError("No Jira issues were provided.")
    keys = [i.get("issue_key") for i in jira_issues]
    if any(not k for k in keys) or len(keys) != len(set(keys)):
        raise ValueError("Jira issues must have unique, non-empty keys.")
    ids = [r.get("requirement_id") for r in requirements]
    if any(not i for i in ids) or len(ids) != len(set(ids)):
        raise ValueError("Requirement IDs must be unique and non-empty.")

    contexts = build_change_request_contexts(requirements)
    if not contexts:
        raise ValueError("No change requests were found in the extracted requirements.")
    stories = [i for i in jira_issues if not _is_epic(i)]
    if not stories:
        raise ValueError("No non-Epic Jira issues are available for analysis.")

    alias_map = alias_map or build_alias_map(requirements, jira_issues)
    statements = extract_dependency_statements(requirements, alias_map)
    roles = structural_roles(statements)
    boundaries = find_boundary_questions(requirements, alias_map)
    valid_ids = set(ids)
    cr_structure = {c["change_request_id"]: any(
        c["change_request_id"] in s["parent_change_requests"] and s["change_type"] in ("ADDED", "CONDITIONAL", "REMOVED")
        for s in statements) for c in contexts}

    total_assessments = len(stories) * len(contexts)
    completed_assessments = 0

    print(f"\nSemantic analysis: {len(stories)} stories x {len(contexts)} change requests")
    assessments = []
    for cr in contexts:
        for issue in stories:
            role = roles.get((issue["issue_key"], cr["change_request_id"]))
            boundary_ids = [b["requirement_id"] for b in boundaries
                            if issue["issue_key"] in b["issue_keys"]
                            and (not b["change_requests"] or cr["change_request_id"] in b["change_requests"])]
            story_statements = [s for s in statements if cr["change_request_id"] in s["parent_change_requests"]
                                and issue["issue_key"] in (s["dependent"]["id"], s["prerequisite"]["id"])]
            assessment = _assess_pair(cr, issue, role, boundary_ids, valid_ids, story_statements,
                                      cr_structure[cr["change_request_id"]])
            assessments.append(assessment)
            completed_assessments += 1

            message = (
                f"Completed assessment {completed_assessments} of {total_assessments}: "
                f"{assessment['assessment_id']} — {assessment['classification']}"
            )
            print(f"  {assessment['assessment_id']}: {assessment['classification']} "
                  f"(model: {assessment['llm_classification']}, source: {assessment['classification_source']})")

            if progress_callback:
                progress_callback({
                    "stage": "impact_analysis",
                    "message": message,
                    "completed": completed_assessments,
                    "total": total_assessments,
                })

    return assessments
