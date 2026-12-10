import copy
import unittest

import support  # noqa: F401
import llm_service
from change_detector import detect_changes
from consistency_validator import validate_analysis
from dependency_analyzer import analyze_dependencies
from dependency_discovery import analyze_dependency_changes
from document_processor import extract_document_text
from missing_story_analyzer import identify_missing_stories
from requirement_extractor import extract_requirements
from story_alias_resolver import build_alias_map
from story_generator import generate_story_proposals


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reqs = extract_requirements(extract_document_text(str(support.CHANGED_DOC)))
        cls.issues = support.jira_issues()
        restore = support.install(llm_service, support.FakeLLM("good"))
        try:
            alias = build_alias_map(cls.reqs, cls.issues)
            cls.impact = detect_changes(cls.reqs, cls.issues, alias)
            cls.dep = analyze_dependencies(cls.impact, cls.issues)
            cls.dep["changes"] = analyze_dependency_changes(cls.reqs, cls.issues, alias)
        finally:
            restore()
        ch = cls.dep["changes"]
        cls.new = ch["proposed_new_dependencies"]
        cls.flat = cls.new + ch["proposed_conditional_dependencies"] + ch["proposed_removed_dependencies"] + ch["awaiting_clarification"]
        cls.missing = identify_missing_stories(cls.reqs, cls.issues, cls.flat, cls.impact, alias)
        cls.props = generate_story_proposals(cls.reqs, cls.issues, cls.impact, cls.missing, cls.flat)

    def parts(self):
        return [copy.deepcopy(x) for x in (self.reqs, self.issues, self.impact, self.dep, self.new, self.missing, self.props)]

    def validate(self, p):
        return validate_analysis(*p)

    def codes(self, p):
        return {d["code"] for d in self.validate(p)["error_details"]}


class ValidatorOnConsistentResult(Base):
    def test_consistent_result_is_valid_but_needs_review_not_completed(self):
        v = self.validate(self.parts())
        self.assertEqual(v["errors"], [])
        self.assertTrue(v["is_valid"])
        self.assertEqual(v["status"], "NEEDS_PRODUCT_OWNER_REVIEW")
        self.assertTrue(v["review_items"])

    def test_completed_only_when_nothing_needs_review(self):
        reqs = [{"requirement_id": "REQ-001", "origin": "CHANGE_REQUEST", "category": "FUNCTIONAL", "description": "d",
                 "source_text": "Orders must be logged.", "parent_change_request": "CR-1", "parent_requirement_id": None}]
        issues = [{"issue_key": "A-1", "summary": "Logging", "issue_type": "Story", "description": "x"}]
        assessment = {"assessment_id": "A-1/CR-1", "issue_key": "A-1", "change_request_id": "CR-1",
                      "requirement_id": "REQ-001", "supporting_requirement_ids": [], "classification": "NO_FUNCTIONAL_CHANGE",
                      "structural_role": None, "requirement_evidence": {"requirement_id": "REQ-001", "quote": "Orders must be logged."},
                      "story_responsibility_evidence": {"quote": "x"}, "confidence": 0.9, "recommended_change": "none",
                      "needs_review": False}
        impact = {"assessments": [assessment], "impacts": [{"issue_key": "A-1", "classification": "NO_FUNCTIONAL_CHANGE",
                                                            "related_requirements": [], "assessments": [assessment]}]}
        v = validate_analysis(reqs, issues, impact, {}, [], [], {"updated_stories": [], "blocked_proposals": [], "new_stories": []})
        self.assertEqual((v["is_valid"], v["status"]), (True, "COMPLETED"))


class ValidatorCatchesProblems(Base):
    def test_functional_impact_without_proposal_or_blocker(self):
        p = self.parts()
        p[6]["updated_stories"] = [u for u in p[6]["updated_stories"] if u["issue_key"] != "SDBP-6"]
        self.assertIn("FUNCTIONAL_IMPACT_WITHOUT_PROPOSAL", self.codes(p))
        self.assertEqual(self.validate(p)["status"], "VALIDATION_FAILED")
        self.assertFalse(self.validate(p)["is_valid"])

    def test_review_required_story_without_blocker(self):
        p = self.parts()
        p[6]["blocked_proposals"] = []
        self.assertIn("REVIEW_IMPACT_WITHOUT_BLOCKER", self.codes(p))

    def test_unchanged_dependency_in_new_list(self):
        p = self.parts()
        p[4].append(p[3]["changes"]["unchanged_dependencies"][0])
        self.assertIn("UNCHANGED_IN_NEW_DEPENDENCIES", self.codes(p))

    def test_existing_edge_reported_as_new(self):
        p = self.parts()
        record = copy.deepcopy(p[3]["changes"]["unchanged_dependencies"][0])
        record["change_type"] = "ADDED"
        record["evidence"] = p[3]["changes"]["proposed_new_dependencies"][0]["evidence"]
        p[3]["changes"]["proposed_new_dependencies"].append(record)
        self.assertIn("EXISTING_EDGE_REPORTED_AS_NEW", self.codes(p))

    def test_dependency_with_unknown_requirement(self):
        p = self.parts()
        p[3]["changes"]["proposed_new_dependencies"][0]["evidence"][0]["requirement_id"] = "REQ-999"
        self.assertIn("DEPENDENCY_UNKNOWN_REQUIREMENT", self.codes(p))

    def test_dependency_without_evidence(self):
        p = self.parts()
        p[3]["changes"]["proposed_new_dependencies"][0]["evidence"] = []
        self.assertIn("DEPENDENCY_NO_EVIDENCE", self.codes(p))

    def test_dependency_resting_on_open_question(self):
        p = self.parts()
        p[3]["changes"]["proposed_new_dependencies"][0]["evidence"][0]["requirement_id"] = "REQ-051"
        self.assertIn("UNRESOLVED_AS_EVIDENCE", self.codes(p))

    def test_unsupported_evidence_text(self):
        p = self.parts()
        p[3]["changes"]["proposed_new_dependencies"][0]["evidence"][0]["text"] = "fabricated evidence"
        self.assertIn("DEPENDENCY_EVIDENCE_MISMATCH", self.codes(p))

    def test_unknown_endpoint_and_undeclared_candidate(self):
        p = self.parts()
        rec = p[3]["changes"]["proposed_new_dependencies"][0]
        rec["prerequisite"], rec["prerequisite_kind"] = "SDBP-77", "ISSUE"
        self.assertIn("DEPENDENCY_UNKNOWN_ENDPOINT", self.codes(p))
        p = self.parts()
        rec = next(r for r in p[3]["changes"]["proposed_new_dependencies"] if r["prerequisite_kind"] == "CANDIDATE")
        rec["prerequisite"] = "U42"
        self.assertIn("DEPENDENCY_UNDECLARED_CANDIDATE", self.codes(p))

    def test_reverse_of_baseline_and_cycle(self):
        p = self.parts()
        rec = copy.deepcopy(p[3]["changes"]["proposed_new_dependencies"][0])
        rec.update(dependent="SDBP-3", prerequisite="SDBP-2", prerequisite_kind="ISSUE", name="SDBP-3 depends on SDBP-2")
        p[3]["changes"]["proposed_new_dependencies"].append(rec)
        codes = self.codes(p)
        self.assertIn("DEPENDENCY_REVERSES_BASELINE", codes)
        self.assertIn("DEPENDENCY_CYCLE", codes)

    def test_duplicate_proposals(self):
        p = self.parts()
        p[3]["changes"]["proposed_new_dependencies"].append(copy.deepcopy(p[3]["changes"]["proposed_new_dependencies"][0]))
        self.assertIn("DEPENDENCY_DUPLICATE", self.codes(p))

    def test_conditional_without_condition(self):
        p = self.parts()
        p[3]["changes"]["proposed_conditional_dependencies"][0]["condition"] = None
        self.assertIn("CONDITIONAL_WITHOUT_CONDITION", self.codes(p))

    def test_contradictory_classification(self):
        p = self.parts()
        for a in p[2]["assessments"]:
            if a["assessment_id"] == "SDBP-2/CR-001":
                a["classification"] = "NO_FUNCTIONAL_CHANGE"
        self.assertIn("CONTRADICTION_DEPENDENT_UNAFFECTED", self.codes(p))

    def test_prerequisite_marked_functional(self):
        p = self.parts()
        for a in p[2]["assessments"]:
            if a["assessment_id"] == "SDBP-3/CR-002":
                a["classification"] = "DIRECT_FUNCTIONAL_CHANGE"
        self.assertIn("CONTRADICTION_PREREQUISITE_FUNCTIONAL", self.codes(p))

    def test_impact_aggregation_mismatch(self):
        p = self.parts()
        next(i for i in p[2]["impacts"] if i["issue_key"] == "SDBP-2")["classification"] = "NO_FUNCTIONAL_CHANGE"
        self.assertIn("IMPACT_AGGREGATION_MISMATCH", self.codes(p))

    def test_missing_assessment_pair(self):
        p = self.parts()
        p[2]["assessments"] = [a for a in p[2]["assessments"] if a["assessment_id"] != "SDBP-7/CR-003"]
        self.assertIn("ASSESSMENT_INCOMPLETE", self.codes(p))

    def test_assessment_based_on_unresolved_requirement(self):
        p = self.parts()
        p[2]["assessments"][0]["requirement_id"] = "REQ-051"
        self.assertIn("ASSESSMENT_UNCONFIRMED_BASIS", self.codes(p))

    def test_evidence_cites_unknown_or_unconfirmed_requirement(self):
        p = self.parts()
        p[2]["assessments"][0]["requirement_evidence"]["requirement_id"] = "REQ-999"
        self.assertIn("ASSESSMENT_EVIDENCE_UNKNOWN_REQUIREMENT", self.codes(p))
        p = self.parts()
        p[2]["assessments"][0]["requirement_evidence"]["requirement_id"] = "REQ-051"
        self.assertIn("ASSESSMENT_EVIDENCE_UNCONFIRMED", self.codes(p))

    def test_evidence_not_in_requirement(self):
        p = self.parts()
        p[2]["assessments"][0]["requirement_evidence"]["quote"] = "words that are not in the requirement"
        self.assertIn("ASSESSMENT_EVIDENCE_NOT_IN_REQUIREMENT", self.codes(p))

    def test_update_proposed_for_dependency_only_story(self):
        p = self.parts()
        update = copy.deepcopy(p[6]["updated_stories"][0])
        update["issue_key"] = "SDBP-3"
        p[6]["updated_stories"].append(update)
        self.assertIn("PROPOSAL_FOR_NON_FUNCTIONAL_IMPACT", self.codes(p))

    def test_duplicate_update_proposals(self):
        p = self.parts()
        p[6]["updated_stories"].append(copy.deepcopy(p[6]["updated_stories"][0]))
        self.assertIn("PROPOSAL_DUPLICATE_UPDATE", self.codes(p))

    def test_proposal_overwriting_description(self):
        p = self.parts()
        p[6]["updated_stories"][0]["proposed_description"] = "completely replaced text"
        self.assertIn("PROPOSAL_OVERWRITES_DESCRIPTION", self.codes(p))

    def test_proposal_with_unknown_requirements(self):
        p = self.parts()
        p[6]["updated_stories"][0]["related_requirements"] = ["REQ-999"]
        self.assertIn("PROPOSAL_BAD_REQUIREMENT_REFS", self.codes(p))

    def test_new_story_duplicating_existing_story(self):
        p = self.parts()
        p[5][0].update(creates_new_story=True, overlapping_issue_keys=["SDBP-5"], blocking_open_questions=[])
        self.assertIn("NEW_STORY_DUPLICATES_EXISTING", self.codes(p))

    def test_unresolved_question_cannot_become_confirmed_story(self):
        p = self.parts()
        p[5][0]["creates_new_story"] = True
        self.assertIn("UNRESOLVED_BECAME_CONFIRMED_STORY", self.codes(p))
        p = self.parts()
        p[6]["new_stories"].append({"candidate_id": "U7", "proposed_summary": "Enhanced"})
        self.assertIn("NEW_STORY_NOT_CONFIRMED_CANDIDATE", self.codes(p))

    def test_requirement_integrity(self):
        p = self.parts()
        p[0][8]["parent_requirement_id"] = None
        self.assertIn("AC_WITHOUT_PARENT", self.codes(p))
        p = self.parts()
        p[0][8]["parent_requirement_id"] = "REQ-999"
        self.assertIn("REQ_UNKNOWN_PARENT", self.codes(p))
        p = self.parts()
        p[0][1]["requirement_id"] = p[0][0]["requirement_id"]
        self.assertIn("REQ_DUPLICATE_ID", self.codes(p))

    def test_jira_write_flag_is_an_error(self):
        p = self.parts()
        p[6]["updated_stories"][0]["jira_write_performed"] = True
        self.assertIn("JIRA_WRITE_FLAG", self.codes(p))


if __name__ == "__main__":
    unittest.main()
