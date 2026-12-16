"""Aggregate per-(story, change request) assessments into one stable impact contract per story."""
from constants import (DEPENDENCY_ONLY, DIRECT, FUNCTIONAL_CLASSIFICATIONS, INDIRECT, NO_CHANGE, REVIEW_REQUIRED,
                       REVIEW_STATUS, SEVERITY, UNCERTAIN)
from semantic_analyzer import analyze_semantic_relevance

LEGACY_IMPACT_TYPE = {DIRECT: "FUNCTIONAL_CHANGE", INDIRECT: "INTERACTION_CHANGE",
                      DEPENDENCY_ONLY: "DEPENDENCY_ONLY", NO_CHANGE: "NO_CHANGE",
                      UNCERTAIN: "UNCERTAIN", REVIEW_REQUIRED: "REVIEW_REQUIRED"}


def _is_epic(issue):
    return str(issue.get("issue_type", "")).strip().lower() == "epic"


def aggregate_assessments(assessments: list, jira_issues: list) -> dict:
    """Pure aggregation (unit-tested). The most severe assessment decides the story's classification."""
    issues = {i["issue_key"]: i for i in jira_issues if i.get("issue_key")}
    by_story = {}
    for item in assessments:
        if item["issue_key"] not in issues:
            raise ValueError(f"Semantic analysis returned unknown issue key: {item['issue_key']}")
        by_story.setdefault(item["issue_key"], []).append(item)

    impacts = []
    for key in sorted(by_story):
        items = sorted(by_story[key], key=lambda a: (-SEVERITY[a["classification"]], a["change_request_id"]))
        top = items[0]
        decisive = [a for a in items if a["classification"] == top["classification"]]
        relevant = [a for a in items if SEVERITY[a["classification"]] >= SEVERITY[REVIEW_REQUIRED]]
        related = sorted({a["requirement_id"] for a in relevant})
        needs_review = any(a["needs_review"] for a in relevant) or top["classification"] in {
            DEPENDENCY_ONLY, UNCERTAIN, REVIEW_REQUIRED}
        impacts.append({
            "issue_key": key, "summary": issues[key].get("summary", ""),
            "classification": top["classification"], "impact_type": LEGACY_IMPACT_TYPE[top["classification"]],
            "related_requirements": related,
            "parent_change_requests": sorted({a["change_request_id"] for a in relevant}),
            "contributing_assessments": [a["assessment_id"] for a in decisive],
            "current_behaviour": top["current_behaviour"], "required_behaviour": top["required_behaviour"],
            "gap": top["gap"], "recommended_change": top["recommended_change"],
            "evidence": top["requirement_evidence"]["quote"], "reason": top["explanation"],
            "confidence": min(a["confidence"] for a in decisive),
            "needs_review": needs_review,
            "review_status": REVIEW_STATUS if needs_review else "NO_REVIEW_FLAGGED",
            "blocking_open_questions": sorted({q for a in relevant for q in a["blocking_open_questions"]}),
            "assessments": items,
        })

    def pick(*classes):
        return [x for x in impacts if x["classification"] in classes]

    return {
        "impacts": impacts, "assessments": assessments,
        "direct_impacts": pick(DIRECT), "indirect_impacts": pick(INDIRECT),
        "dependency_only_impacts": pick(DEPENDENCY_ONLY), "no_change_impacts": pick(NO_CHANGE),
        "uncertain_impacts": pick(UNCERTAIN, REVIEW_REQUIRED),
        "unaffected_impacts": pick(NO_CHANGE, DEPENDENCY_ONLY),
        "model_disagreements": [
            {"assessment_id": a["assessment_id"], "model_classification": a["llm_classification"],
             "final_classification": a["classification"], "source": a["classification_source"],
             "reason": a["reasons"][0] if a["reasons"] else ""}
            for a in assessments if a.get("model_disagreement")],
        "excluded_epics": sorted(k for k, v in issues.items() if _is_epic(v)),
        "summary": {"total_issues_analyzed": len(impacts), "total_assessments": len(assessments),
                    "directly_affected": len(pick(DIRECT)), "indirectly_affected": len(pick(INDIRECT)),
                    "dependency_only": len(pick(DEPENDENCY_ONLY)), "no_functional_change": len(pick(NO_CHANGE)),
                    "uncertain_or_review_required": len(pick(UNCERTAIN, REVIEW_REQUIRED)),
                    "unaffected": len(pick(NO_CHANGE, DEPENDENCY_ONLY)),
                    "model_disagreements": sum(1 for a in assessments if a.get("model_disagreement"))},
    }


def detect_changes(requirements, jira_issues, alias_map=None, progress_callback=None):
    raw = analyze_semantic_relevance(
        requirements, jira_issues, alias_map=alias_map,
        progress_callback=progress_callback
    )
    if not isinstance(raw, list):
        raise ValueError("Semantic analyzer must return a list of assessments.")
    return aggregate_assessments(raw, jira_issues)
