import json
import unittest

import support  # noqa: F401
import llm_service
from change_detector import aggregate_assessments, detect_changes
from constants import (DEPENDENCY_ONLY, DIRECT, INDIRECT, NO_CHANGE, REVIEW_REQUIRED, UNCERTAIN)
from document_processor import extract_document_text
from requirement_extractor import extract_requirements
from semantic_analyzer import analyze_semantic_relevance, reconcile_classification


class ReconciliationRules(unittest.TestCase):
    def r(self, llm, role, evidence=True, vocab=True, title=False, boundary=False, structure=False):
        return reconcile_classification(llm, role, evidence, vocab, title, boundary, structure)[0]

    def test_dependent_of_changed_dependency_cannot_be_unaffected(self):
        for wrong in (NO_CHANGE, DEPENDENCY_ONLY, UNCERTAIN, None):
            self.assertEqual(self.r(wrong, "DEPENDENT_CHANGED"), DIRECT, wrong)

    def test_dependent_without_shared_vocabulary_goes_to_review_not_direct(self):
        self.assertEqual(self.r(NO_CHANGE, "DEPENDENT_CHANGED", vocab=False), REVIEW_REQUIRED)

    def test_llm_functional_answer_is_kept_when_structure_agrees(self):
        self.assertEqual(self.r(INDIRECT, "DEPENDENT_CHANGED"), INDIRECT)

    def test_prerequisite_is_dependency_only_and_never_functional(self):
        self.assertEqual(self.r(NO_CHANGE, "PREREQUISITE_CHANGED"), DEPENDENCY_ONLY)
        self.assertEqual(self.r(DIRECT, "PREREQUISITE_CHANGED"), DEPENDENCY_ONLY)      # document wins over the model
        self.assertEqual(reconcile_classification(DIRECT, "PREREQUISITE_CHANGED", True, True, False, False)[1],
                         "STRUCTURAL_DISAGREEMENT")

    def test_unchanged_participant(self):
        self.assertEqual(self.r(NO_CHANGE, "UNCHANGED_PARTICIPANT"), NO_CHANGE)
        self.assertEqual(self.r(DIRECT, "UNCHANGED_PARTICIPANT"), NO_CHANGE)           # recorded as disagreement

    def test_no_structure_unverified_functional_claim_goes_to_review(self):
        self.assertEqual(self.r(DIRECT, None, evidence=False), REVIEW_REQUIRED)
        self.assertEqual(self.r(DIRECT, None, evidence=True, vocab=True), DIRECT)

    def test_model_only_claim_is_discarded_when_the_document_names_the_affected_stories(self):
        final, source, reasons = reconcile_classification(DIRECT, None, True, True, False, False, True)
        self.assertEqual((final, source), (NO_CHANGE, "UNCORROBORATED_MODEL_CLAIM_DISCARDED"))
        self.assertTrue(reasons)
        self.assertEqual(self.r(INDIRECT, None, structure=True), NO_CHANGE)

    def test_model_only_claim_survives_only_when_document_has_no_dependency_structure(self):
        self.assertEqual(self.r(DIRECT, None, evidence=True, vocab=True, structure=False), DIRECT)
        self.assertEqual(self.r(DIRECT, None, evidence=False, vocab=True, structure=False), REVIEW_REQUIRED)

    def test_no_structure_no_change_with_strong_title_overlap_is_not_accepted(self):
        self.assertEqual(self.r(NO_CHANGE, None, title=True), REVIEW_REQUIRED)
        self.assertEqual(self.r(NO_CHANGE, None, title=False), NO_CHANGE)

    def test_missing_llm_answer_is_uncertain_not_unaffected(self):
        self.assertEqual(self.r(None, None), UNCERTAIN)

    def test_open_boundary_question_forces_review(self):
        for base in (NO_CHANGE, DEPENDENCY_ONLY, UNCERTAIN):
            self.assertEqual(self.r(base, "UNCHANGED_PARTICIPANT", boundary=True), REVIEW_REQUIRED)
        self.assertEqual(self.r(DIRECT, "DEPENDENT_CHANGED", boundary=True), DIRECT)


class ClaimFlowImpact(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reqs = extract_requirements(extract_document_text(str(support.CHANGED_DOC)))
        cls.issues = support.jira_issues()

    def run_mode(self, mode):
        restore = support.install(llm_service, support.FakeLLM(mode))
        try:
            return detect_changes(self.reqs, self.issues)
        finally:
            restore()

    def classes(self, result):
        return {i["issue_key"]: i["classification"] for i in result["impacts"]}

    def assert_expected(self, result):
        c = self.classes(result)
        self.assertEqual(c["SDBP-2"], DIRECT)
        self.assertEqual(c["SDBP-4"], DIRECT)
        self.assertEqual(c["SDBP-6"], DIRECT)
        self.assertIn(c["SDBP-3"], {NO_CHANGE, DEPENDENCY_ONLY})
        self.assertIn(c["SDBP-7"], {NO_CHANGE, DEPENDENCY_ONLY})
        self.assertEqual(c["SDBP-5"], REVIEW_REQUIRED)        # U4/U7 boundary

    def test_expected_outcome_with_a_competent_model(self):
        self.assert_expected(self.run_mode("good"))

    def test_expected_outcome_even_when_model_says_everything_is_unaffected(self):
        result = self.run_mode("bad")        # the original defect
        self.assert_expected(result)
        overridden = [a for a in result["assessments"] if a["classification_source"] == "STRUCTURAL_OVERRIDE"]
        self.assertEqual({a["assessment_id"] for a in overridden}, {"SDBP-2/CR-001", "SDBP-6/CR-002", "SDBP-4/CR-003"})
        self.assertTrue(all(a["llm_classification"] == NO_CHANGE and a["needs_review"] for a in overridden))
        self.assertTrue(all(a["confidence"] <= 0.6 for a in overridden))

    def test_every_story_is_assessed_against_every_change_request(self):
        result = self.run_mode("good")
        self.assertEqual(len(result["assessments"]), 6 * 3)
        self.assertEqual(result["excluded_epics"], ["SDBP-1"])

    def test_assessment_carries_required_fields(self):
        result = self.run_mode("good")
        a = next(x for x in result["assessments"] if x["assessment_id"] == "SDBP-6/CR-002")
        for field in ("requirement_id", "parent_change_request", "issue_key", "classification", "requirement_evidence",
                      "story_responsibility_evidence", "explanation", "recommended_change",
                      "confidence", "needs_review", "uncertainty"):
            self.assertIn(field, a)
        self.assertEqual((a["requirement_id"], a["parent_change_request"]), ("REQ-016", "CR-002"))
        self.assertIn("coverage", " ".join(e["text"] for e in a["dependency_evidence"]).lower())
        self.assertEqual(len({e["requirement_id"] for e in a["dependency_evidence"]}), len(a["dependency_evidence"]))
        self.assertTrue(a["story_responsibility_evidence"]["quote"])

    def test_requirement_quotes_are_verified_against_requirement_text(self):
        result = self.run_mode("good")
        by_id = {r["requirement_id"]: r for r in self.reqs}
        for a in result["assessments"]:
            text = by_id[a["requirement_id"]]["source_text"].lower()
            self.assertIn(a["requirement_evidence"]["quote"].lower()[:30], text + " ".join(
                by_id[s]["source_text"].lower() for s in a["supporting_requirement_ids"]))

    def test_unverifiable_model_quote_is_replaced_by_real_requirement_text(self):
        def llm(prompt, json_mode=False):
            key, cr, statement = support._pair(prompt)
            return support.pair_json("DIRECT_FUNCTIONAL_CHANGE", "invented quote that is not in the document at all")
        restore = support.install(llm_service, llm)
        try:
            result = detect_changes(self.reqs, self.issues)
        finally:
            restore()
        a = next(x for x in result["assessments"] if x["assessment_id"] == "SDBP-3/CR-003")
        self.assertEqual(a["requirement_evidence"]["basis"], "CHANGE_REQUEST_STATEMENT")
        self.assertEqual(a["classification"], NO_CHANGE)              # uncorroborated claim: discarded, recorded
        self.assertTrue(a["model_disagreement"])

    def test_prerequisite_claimed_as_functional_is_downgraded(self):
        def llm(prompt, json_mode=False):
            key, cr, statement = support._pair(prompt)
            return support.pair_json("DIRECT_FUNCTIONAL_CHANGE", statement)
        restore = support.install(llm_service, llm)
        try:
            result = detect_changes(self.reqs, self.issues)
        finally:
            restore()
        c = {a["assessment_id"]: a["classification"] for a in result["assessments"]}
        self.assertEqual(c["SDBP-3/CR-002"], DEPENDENCY_ONLY)       # prerequisite only
        self.assertEqual(c["SDBP-6/CR-002"], DIRECT)

    def test_garbage_model_output_yields_uncertainty_not_unaffected(self):
        result = self.run_mode("garbage")
        a = next(x for x in result["assessments"] if x["assessment_id"] == "SDBP-7/CR-003")
        self.assertEqual(a["classification"], UNCERTAIN)
        self.assertTrue(a["needs_review"])
        self.assertTrue(any("could not be validated" in r for r in a["reasons"]))
        # structure still decides the clearly structural cases
        self.assertEqual(self.classes(result)["SDBP-6"], DIRECT)

    def test_model_unavailable_raises_instead_of_returning_partial_results(self):
        restore = support.install(llm_service, support.FakeLLM("unavailable"))
        try:
            with self.assertRaises(llm_service.LLMUnavailableError):
                detect_changes(self.reqs, self.issues)
        finally:
            restore()

    def test_open_questions_are_not_used_as_basis(self):
        result = self.run_mode("good")
        origins = {r["requirement_id"]: r["origin"] for r in self.reqs}
        for a in result["assessments"]:
            self.assertEqual(origins[a["requirement_id"]], "CHANGE_REQUEST")

    def test_multi_requirement_blob_is_not_accepted_as_a_quote(self):
        def llm(prompt, json_mode=False):
            key, cr, statement = support._pair(prompt)
            blob = "\n".join(r["source_text"] for r in self.reqs if r.get("parent_change_request") == cr
                             and r["origin"] == "ACCEPTANCE_CRITERION")
            item = json.loads(support.pair_json("DIRECT_FUNCTIONAL_CHANGE", statement))
            item["requirement_quote"] = blob               # full multi-requirement blob, not truncated
            return json.dumps(item)
        restore = support.install(llm_service, llm)
        try:
            result = detect_changes(self.reqs, self.issues)
        finally:
            restore()
        for a in result["assessments"]:
            self.assertEqual(a["requirement_evidence"]["basis"], "CHANGE_REQUEST_STATEMENT")

    def test_evidence_is_attributed_to_the_requirement_that_contains_it(self):
        ac = next(r for r in self.reqs if r["description"].startswith("Obtain a positive coverage decision"))
        def llm(prompt, json_mode=False):
            key, cr, statement = support._pair(prompt)
            return support.pair_json("DIRECT_FUNCTIONAL_CHANGE", ac["source_text"] if cr == "CR-002" else statement)
        restore = support.install(llm_service, llm)
        try:
            result = detect_changes(self.reqs, self.issues)
        finally:
            restore()
        a = next(x for x in result["assessments"] if x["assessment_id"] == "SDBP-6/CR-002")
        self.assertEqual(a["requirement_evidence"]["requirement_id"], ac["requirement_id"])
        self.assertEqual(a["requirement_id"], "REQ-016")           # the assessment still belongs to the change request

    def test_model_confidence_is_capped_and_best_match_text_is_not_labelled_verified(self):
        result = self.run_mode("qwen_replay")                      # the model reports confidence 1.0
        self.assertTrue(all(a["confidence"] <= 0.9 for a in result["assessments"]))
        best = [a for a in result["assessments"] if a["story_responsibility_evidence"]["source"] == "JIRA_TEXT_BEST_MATCH"]
        self.assertTrue(best and all(a["story_responsibility_evidence"]["verified"] is False for a in best))

    def test_aggregation_uses_most_severe_assessment(self):
        base = lambda cls, cr: {"assessment_id": f"S-1/{cr}", "issue_key": "S-1", "change_request_id": cr,
                                "classification": cls, "needs_review": True, "confidence": 0.8, "requirement_id": "REQ-1",
                                "current_behaviour": "", "required_behaviour": "", "gap": "", "recommended_change": "",
                                "requirement_evidence": {"quote": "q"}, "explanation": "e", "blocking_open_questions": []}
        result = aggregate_assessments([base(NO_CHANGE, "CR-1"), base(DIRECT, "CR-2")],
                                       [{"issue_key": "S-1", "summary": "s", "issue_type": "Story"}])
        self.assertEqual(result["impacts"][0]["classification"], DIRECT)
        self.assertEqual(result["impacts"][0]["parent_change_requests"], ["CR-2"])

    def test_aggregation_rejects_unknown_issue(self):
        with self.assertRaises(ValueError):
            aggregate_assessments([{"issue_key": "X-9", "classification": NO_CHANGE}], [])

    def test_input_validation(self):
        with self.assertRaises(ValueError):
            analyze_semantic_relevance([], self.issues)
        with self.assertRaises(ValueError):
            analyze_semantic_relevance(self.reqs, [])


if __name__ == "__main__":
    unittest.main()
