"""Map the labels used inside a requirements document (e.g. "U3") to Jira issues.

Nothing here is hardcoded: the document's own "story list" (records with origin
STORY_REFERENCE) provides label -> title, and the title is matched against the
summaries of the Jira issues that were fetched at run time. Labels that have
no Jira counterpart but are specified as a proposed story become *candidates*
(never invented Jira keys).
"""
import re
from difflib import SequenceMatcher

from constants import OPEN_QUESTION, PROPOSED_STORY_SPECIFICATION, STORY_REFERENCE
from requirement_extractor import CR_ID_RE, STORY_REF_RE, story_refs
from text_utils import normalize_text, tokenize

MATCH_THRESHOLD = 0.75
MIN_GAP = 0.08


def _is_epic(issue):
    return str(issue.get("issue_type", "")).strip().lower() == "epic"


def _title_score(left: str, right: str) -> float:
    a, b = normalize_text(left), normalize_text(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = tokenize(a), tokenize(b)
    containment = len(ta & tb) / min(len(ta), len(tb)) if ta and tb else 0.0
    return max(SequenceMatcher(None, a, b).ratio(), containment * 0.95)


def build_alias_map(requirements: list, jira_issues: list) -> dict:
    stories = [i for i in jira_issues if i.get("issue_key") and not _is_epic(i)]
    keys = {i["issue_key"] for i in jira_issues if i.get("issue_key")}
    labels, ambiguous, unmapped = {}, [], []
    for req in requirements:
        if req.get("origin") != STORY_REFERENCE:
            continue
        label, title = req.get("story_label"), req.get("story_title", "")
        scored = sorted(((_title_score(title, s.get("summary", "")), s["issue_key"]) for s in stories),
                        reverse=True)
        if scored and scored[0][0] >= MATCH_THRESHOLD and (len(scored) == 1 or scored[0][0] - scored[1][0] >= MIN_GAP):
            labels[label] = {"issue_key": scored[0][1], "title": title, "match_score": round(scored[0][0], 3),
                             "method": "TITLE_MATCH", "requirement_id": req["requirement_id"]}
        elif scored and scored[0][0] >= MATCH_THRESHOLD:
            ambiguous.append({"label": label, "title": title, "candidates": [k for _, k in scored[:2]]})
        else:
            unmapped.append({"label": label, "title": title})
    candidates = {}
    for req in requirements:
        if req.get("origin") == PROPOSED_STORY_SPECIFICATION and req.get("candidate_label"):
            label = req["candidate_label"]
            if label not in labels:
                candidates[label] = {"candidate_id": label, "title": req.get("candidate_title", ""),
                                     "requirement_id": req["requirement_id"]}
    return {"labels": labels, "candidates": candidates, "jira_keys": sorted(keys),
            "ambiguous_labels": ambiguous, "unmapped_labels": [u for u in unmapped if u["label"] not in candidates]}


def resolve_ref(ref: str, alias_map: dict) -> dict:
    """Resolve a document reference to {"kind": ISSUE|CANDIDATE|UNRESOLVED, "id": ...}."""
    if ref in alias_map.get("labels", {}):
        return {"kind": "ISSUE", "id": alias_map["labels"][ref]["issue_key"], "ref": ref}
    if ref in alias_map.get("candidates", {}):
        return {"kind": "CANDIDATE", "id": ref, "ref": ref}
    if ref in alias_map.get("jira_keys", []):
        return {"kind": "ISSUE", "id": ref, "ref": ref}
    return {"kind": "UNRESOLVED", "id": ref, "ref": ref}


BOUNDARY_WORDS = re.compile(r"\b(separate|extension|extend|distinct|part of|merge|overlap|duplicate|split)\b",
                            re.IGNORECASE)


def find_boundary_questions(requirements: list, alias_map: dict) -> list:
    """Open questions that ask whether a proposed capability is separate from an existing story.

    Returns [{"requirement_id", "issue_keys", "candidate_ids", "change_requests", "text"}].
    """
    result = []
    for req in requirements:
        if req.get("origin") != OPEN_QUESTION:
            continue
        text = req.get("source_text") or req.get("description", "")
        if not BOUNDARY_WORDS.search(text):
            continue
        refs = [resolve_ref(r, alias_map) for r in story_refs(text)]
        issues = [r["id"] for r in refs if r["kind"] == "ISSUE"]
        candidates = [r["id"] for r in refs if r["kind"] == "CANDIDATE"]
        if issues and candidates:
            crs = list(dict.fromkeys(([req["parent_change_request"]] if req.get("parent_change_request") else [])
                                     + list(req.get("related_change_requests") or [])))
            result.append({"requirement_id": req["requirement_id"], "issue_keys": list(dict.fromkeys(issues)),
                           "candidate_ids": list(dict.fromkeys(candidates)), "change_requests": crs,
                           "text": text})
    return result
