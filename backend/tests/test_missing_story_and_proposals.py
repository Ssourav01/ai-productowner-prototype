import copy
import unittest

import support  # noqa: F401
import llm_service
from change_detector import detect_changes
from dependency_discovery import analyze_dependency_changes
from document_processor import extract_document_text
from missing_story_analyzer import ST_BOUNDARY, ST_CANDIDATE, ST_DUPLICATE, identify_missing_stories
from requirement_extractor import extract_requirements
from story_alias_resolver import build_alias_map
from story_generator import generate_story_proposals


def spec_reqs(title, story, criteria, label="U9"):
    reqs = [{"requirement_id": "REQ-001", "origin": "PROPOSED_STORY_SPECIFICATION", "category": "FUNCTIONAL",
             "description": story, "source_text": story, "candidate_label": label, "candidate_title": title,
             "parent_change_request": None, "related_change_requests": []}]
    for i, c in enumerate(criteria, start=2):
        reqs.append({"requirement_id": f"REQ-{i:03d}", "origin": "ACCEPTANCE_CRITERION", "category": "FUNCTIONAL",
                     "description": c, "source_text": c, "parent_requirement_id": "REQ-001"})
    return reqs


class MissingStories(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reqs = extract_requirements(extract_document_text(str(support.CHANGED_DOC)))
        cls.issues = support.jira_issues()

    def test_u7_is_reported_but_not_created_while_boundary_is_open(self):
        result = identify_missing_stories(self.reqs, self.issues, [])
        self.assertEqual(len(result), 1)
        u7 = result[0]
        self.assertEqual((u7["candidate_id"], u7["status"]), ("U7", ST_BOUNDARY))
        self.assertFalse(u7["creates_new_story"])
        self.assertEqual(u7["coverage_status"], "UNCERTAIN")
        self.assertTrue(u7["blocking_open_questions"])
        self.assertEqual(len(u7["acceptance_criteria"]), 6)

    def test_functional_duplicate_detected_even_with_different_title(self):
        reqs = spec_reqs("Policy Check Service", "As a policy service, I want the system to verify whether reported damage "
                         "is covered by the customer's policy so ineligible claims are not approved.",
                         ["Retrieve the customer's active policy.", "Check policy start and expiry dates.",
                          "Return a coverage decision and maximum eligible compensation."])
        result = identify_missing_stories(reqs, self.issues, [])
        self.assertEqual(result[0]["status"], ST_DUPLICATE)
        self.assertIn("SDBP-3", result[0]["overlapping_issue_keys"])
        self.assertFalse(result[0]["creates_new_story"])

    def test_genuinely_new_capability_is_a_candidate_for_review(self):
        reqs = spec_reqs("Customer Notification Dispatch", "As a customer, I want email alerts when my claim status "
                         "changes so that I stay informed.", ["Send an email on every status change.",
                                                              "Record delivery failures."])
        result = identify_missing_stories(reqs, self.issues, [])
        self.assertEqual(result[0]["status"], ST_CANDIDATE)
        self.assertTrue(result[0]["creates_new_story"])
        self.assertEqual(result[0]["review_status"], "REQUIRES_PRODUCT_OWNER_REVIEW")

    def test_input_validation(self):
        with self.assertRaises(ValueError):
            identify_missing_stories([], self.issues, [])
        with self.assertRaises(ValueError):
            identify_missing_stories(self.reqs, [], [])


class Proposals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reqs = extract_requirements(extract_document_text(str(support.CHANGED_DOC)))
        cls.issues = support.jira_issues()
        restore = support.install(llm_service, support.FakeLLM("bad"))
        try:
            cls.impact = detect_changes(cls.reqs, cls.issues)
            alias = build_alias_map(cls.reqs, cls.issues)
            cls.changes = analyze_dependency_changes(cls.reqs, cls.issues, alias)
        finally:
            restore()
        cls.all_changes = (cls.changes["proposed_new_dependencies"] + cls.changes["proposed_conditional_dependencies"]
                           + cls.changes["proposed_removed_dependencies"] + cls.changes["awaiting_clarification"])
        cls.missing = identify_missing_stories(cls.reqs, cls.issues, cls.all_changes, cls.impact)
        cls.proposals = generate_story_proposals(cls.reqs, cls.issues, cls.impact, cls.missing, cls.all_changes)

    def test_every_functionally_affected_story_has_a_proposal(self):
        self.assertEqual({u["issue_key"] for u in self.proposals["updated_stories"]}, {"SDBP-2", "SDBP-4", "SDBP-6"})

    def test_every_review_required_story_has_an_explicit_blocker(self):
        blocked = {b["issue_key"]: b for b in self.proposals["blocked_proposals"]}
        self.assertEqual(set(blocked), {"SDBP-5"})
        self.assertEqual(blocked["SDBP-5"]["status"], "BLOCKED_PENDING_CLARIFICATION")
        self.assertIn("REQ-051", blocked["SDBP-5"]["blocking_open_questions"])

    def test_dependency_only_and_unchanged_stories_get_no_functional_update(self):
        keys = {u["issue_key"] for u in self.proposals["updated_stories"]}
        self.assertFalse(keys & {"SDBP-3", "SDBP-7"})

    def test_existing_description_is_never_overwritten(self):
        issues = {i["issue_key"]: i for i in self.issues}
        for u in self.proposals["updated_stories"]:
            existing = issues[u["issue_key"]]["description"]
            self.assertTrue(u["proposed_description"].startswith(existing))
            self.assertEqual(u["description_patch"]["operation"], "APPEND_SECTION")
            self.assertFalse(u["description_patch"]["applied"])
            self.assertIn("pending Product Owner review", u["description_patch"]["section_text"])

    def test_proposal_completeness(self):
        u = next(x for x in self.proposals["updated_stories"] if x["issue_key"] == "SDBP-2")
        self.assertEqual(u["parent_change_requests"], ["CR-001"])
        self.assertEqual(len(u["acceptance_criteria"]), 5)
        self.assertTrue(u["evidence"] and u["rationale"] and u["related_requirements"])
        self.assertEqual(u["review_status"], "REQUIRES_PRODUCT_OWNER_REVIEW")
        implication = u["dependency_implications"]
        self.assertEqual([(d["name"], d["change_type"], d["condition"] is not None) for d in implication],
                         [("SDBP-2 depends on SDBP-4", "CONDITIONAL", True)])
        self.assertTrue(u["unresolved_questions"])       # CR-001 open questions travel with the proposal
        self.assertTrue(u["needs_clarification_before_implementation"])

    def test_u7_is_not_created_as_a_story_and_is_deferred(self):
        self.assertEqual(self.proposals["new_stories"], [])
        self.assertEqual([d["candidate_id"] for d in self.proposals["deferred_candidates"]], ["U7"])
        self.assertEqual(self.proposals["deferred_candidates"][0]["status"], ST_BOUNDARY)

    def test_sdbp4_proposal_does_not_absorb_u7_acceptance_criteria(self):
        u = next(x for x in self.proposals["updated_stories"] if x["issue_key"] == "SDBP-4")
        texts = " ".join(c["text"] for c in u["acceptance_criteria"])
        self.assertIn("Identify claims classified as high risk", texts)
        self.assertNotIn("Make the verification result available to U3", texts)
        self.assertEqual(len(u["acceptance_criteria"]), 5)

    def test_proposal_validation_of_inputs(self):
        with self.assertRaises(ValueError):
            generate_story_proposals([], self.issues, self.impact, [])
        with self.assertRaises(ValueError):
            generate_story_proposals(self.reqs, self.issues, "x", [])

    def test_no_new_story_for_functionality_already_in_an_update(self):
        impact = copy.deepcopy(self.impact)
        missing = [{"candidate_id": "U9", "title": "X", "description": "d", "acceptance_criteria": [], "status": ST_DUPLICATE,
                    "creates_new_story": False, "related_requirements": [], "parent_change_requests": [],
                    "related_dependencies": [], "reason": "dup", "blocking_open_questions": []}]
        result = generate_story_proposals(self.reqs, self.issues, impact, missing, [])
        self.assertEqual(result["new_stories"], [])


if __name__ == "__main__":
    unittest.main()
