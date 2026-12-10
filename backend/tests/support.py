"""Shared test support: import path, Jira fixtures and fake LLMs.

The Jira fixtures are TEST DATA ONLY. They are shaped like Jira Cloud REST responses and are passed through the
production jira_service.process_jira_issues(); nothing from them is hard-coded in production code.
"""
import json
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

DATA = Path(__file__).resolve().parent / "data"
CHANGED_DOC = DATA / "ClaimFlow_Changed_Business_Requirements.docx"

import llm_service  # noqa: E402
from jira_service import process_jira_issues  # noqa: E402

BLOCKS = {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"}


def _adf(text):
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


STORIES = {
    "SDBP-2": ("Claim Approval and Settlement Decision",
               "As an insurance claims manager, I want the system to determine whether a claim can be approved and "
               "settled so customers receive compensation according to their policy. Acceptance criteria: Retrieve the "
               "submitted claim. Receive the policy coverage decision. Receive the fraud risk assessment. Approve claims "
               "only when required checks are satisfied. Reject claims that violate policy conditions. Calculate the "
               "eligible settlement amount. Record the final decision and its justification."),
    "SDBP-3": ("Insurance Policy Coverage Verification",
               "As an insurance policy service, I want the system to verify whether reported damage is covered by the "
               "customer's policy so ineligible claims are not approved. Acceptance criteria: Retrieve the customer's "
               "active policy. Identify the applicable coverage type. Check policy start and expiry dates. Verify whether "
               "reported damage is covered. Apply policy-specific exclusions and deductibles. Return a coverage decision "
               "and maximum eligible compensation."),
    "SDBP-4": ("Fraud Risk Assessment",
               "As an insurance investigation system, I want the system to assess fraud risk associated with a submitted "
               "claim so suspicious claims can be investigated before settlement. Acceptance criteria: Receive verified "
               "claim information. Analyse inconsistencies in submitted evidence. Identify suspicious claim patterns. "
               "Calculate a fraud risk score. Classify claims as low, medium or high risk. Send high-risk claims for "
               "investigation. Return the assessment and supporting reasons."),
    "SDBP-5": ("Claim Evidence Verification",
               "As a claims verification specialist, I want the system to validate customer-submitted evidence so claim "
               "decisions are based on reliable information. Acceptance criteria: Receive photographs, invoices and "
               "supporting documents. Verify required evidence has been submitted. Extract details such as damage date, "
               "location and estimated cost. Identify missing or inconsistent information. Flag potentially manipulated "
               "or unreadable documents for review. Produce a verified evidence report."),
    "SDBP-6": ("Repair Assignment and Contractor Selection",
               "As a claims operations manager, I want the system to assign an approved repair job to a suitable "
               "contractor so covered property damage can be repaired. Acceptance criteria: Receive verified damage "
               "information. Retrieve available contractors and service areas. Compare availability, estimated cost and "
               "specialisation. Select an eligible contractor. Generate a repair assignment. Record contractor acceptance "
               "or rejection. Prevent duplicate repair assignments."),
    "SDBP-7": ("Contractor Availability and Cost Assessment",
               "As a contractor management system, I want the system to evaluate contractor availability and repair "
               "estimates so assignments are made to suitable contractors. Acceptance criteria: Retrieve contractors "
               "registered for the damage category. Check their service areas. Retrieve available appointment slots. "
               "Obtain repair estimates. Compare estimates against configured limits. Return eligible contractors and "
               "estimated costs."),
}
# (prerequisite, dependent): "prerequisite blocks dependent"
BASELINE_BLOCKS = [("SDBP-3", "SDBP-2"), ("SDBP-4", "SDBP-2"), ("SDBP-5", "SDBP-4"), ("SDBP-5", "SDBP-6"),
                   ("SDBP-7", "SDBP-6")]


def raw_jira_issues(blocks=None, extra_links=None):
    blocks = BASELINE_BLOCKS if blocks is None else blocks
    raw = [{"key": "SDBP-1", "fields": {"summary": "ClaimFlow", "description": None, "issuetype": {"name": "Epic"},
                                          "issuelinks": [], "status": {"name": "To Do"}}}]
    by_key = {}
    for key, (summary, description) in STORIES.items():
        issue = {"key": key, "fields": {"summary": summary, "description": _adf(description),
                                        "issuetype": {"name": "Story"}, "status": {"name": "To Do"},
                                        "parent": {"key": "SDBP-1"}, "issuelinks": []}}
        by_key[key] = issue
        raw.append(issue)
    for prerequisite, dependent in blocks:
        # Jira stores the link on both issues: on the blocker as outwardIssue, on the blocked issue as inwardIssue.
        by_key[prerequisite]["fields"]["issuelinks"].append({"type": BLOCKS, "outwardIssue": {"key": dependent}})
        by_key[dependent]["fields"]["issuelinks"].append({"type": BLOCKS, "inwardIssue": {"key": prerequisite}})
    for key, link in (extra_links or []):
        by_key[key]["fields"]["issuelinks"].append(link)
    return raw


def jira_issues(**kwargs):
    return process_jira_issues(raw_jira_issues(**kwargs))


# ---------------------------------------------------------------------------------------------------------------
# Fake LLMs
# ---------------------------------------------------------------------------------------------------------------
GOOD_ANSWERS = {("SDBP-2", "CR-001"): "DIRECT_FUNCTIONAL_CHANGE", ("SDBP-6", "CR-002"): "DIRECT_FUNCTIONAL_CHANGE",
                ("SDBP-4", "CR-003"): "DIRECT_FUNCTIONAL_CHANGE", ("SDBP-3", "CR-002"): "DEPENDENCY_ONLY",
                ("SDBP-4", "CR-001"): "DEPENDENCY_ONLY", ("SDBP-5", "CR-003"): "NO_FUNCTIONAL_CHANGE"}


def _pair(prompt):
    key = re.search(r"TARGET_STORY_KEY:\s*(\S+)", prompt).group(1)
    cr = re.search(r"CHANGE_REQUEST_ID:\s*(\S+)", prompt).group(1)
    statement = re.search(r"CHANGE REQUEST STATEMENT \(REQ-\d+\):\n(.*)", prompt).group(1)
    return key, cr, statement


def pair_json(classification, statement, explanation="test", confidence=0.9, story_quote="NOT_SPECIFIED"):
    return json.dumps({"classification": classification, "related_requirement_ids": [],
                       "requirement_quote": statement[:70], "story_quote": story_quote,
                       "current_behaviour": "current", "required_behaviour": "required", "gap": "gap",
                       "recommended_change": "change", "explanation": explanation, "uncertainty": "none",
                       "confidence": confidence})


# Replay of what the real qwen2.5:7b answered in the user's run (llm_classification per story / change request).
# It over-claims: "direct change" for stories that the document says are untouched.
D, I, N = "DIRECT_FUNCTIONAL_CHANGE", "INDIRECT_FUNCTIONAL_CHANGE", "NO_FUNCTIONAL_CHANGE"
QWEN_REPLAY = {("SDBP-2", "CR-001"): D, ("SDBP-2", "CR-002"): D, ("SDBP-2", "CR-003"): D,
               ("SDBP-3", "CR-001"): D, ("SDBP-3", "CR-002"): D, ("SDBP-3", "CR-003"): I,
               ("SDBP-4", "CR-001"): D, ("SDBP-4", "CR-002"): N, ("SDBP-4", "CR-003"): D,
               ("SDBP-5", "CR-001"): D, ("SDBP-5", "CR-002"): D, ("SDBP-5", "CR-003"): D,
               ("SDBP-6", "CR-001"): N, ("SDBP-6", "CR-002"): D, ("SDBP-6", "CR-003"): N,
               ("SDBP-7", "CR-001"): N, ("SDBP-7", "CR-002"): D, ("SDBP-7", "CR-003"): N}


class FakeLLM:
    """Callable replacement for llm_service.generate_response."""

    def __init__(self, mode="good", supplement=None):
        self.mode, self.supplement, self.calls = mode, supplement, []

    def __call__(self, prompt, json_mode=False):
        self.calls.append(prompt)
        if self.mode == "unavailable":
            raise llm_service.LLMUnavailableError("Ollama is not running (test)")
        if "TARGET_STORY_KEY:" in prompt:
            key, cr, statement = _pair(prompt)
            if self.mode == "garbage":
                return "I think maybe it is affected."
            if self.mode == "bad":          # reproduces the original defect: everything is "not affected"
                return pair_json("NO_FUNCTIONAL_CHANGE", statement, "no change", 0.9)
            if self.mode == "overclaim":    # model says "direct change" for every pair
                return pair_json("DIRECT_FUNCTIONAL_CHANGE", statement)
            if self.mode == "qwen_replay":  # exact answers of the real model in the reported run
                return pair_json(QWEN_REPLAY[(key, cr)], statement, "model explanation (replayed)", 1.0)
            return pair_json(GOOD_ANSWERS.get((key, cr), "NO_FUNCTIONAL_CHANGE"), statement)
        if "reviewing dependency changes" in prompt:
            return json.dumps({"dependencies": self.supplement or []})
        if "Extract requirements from SECTION" in prompt:
            return json.dumps({"requirements": []})
        raise AssertionError("Unexpected prompt")


def install(monkeypatch_target, llm):
    """unittest-friendly patching helper: returns a restore function."""
    original = monkeypatch_target.generate_response
    monkeypatch_target.generate_response = llm
    return lambda: setattr(monkeypatch_target, "generate_response", original)
