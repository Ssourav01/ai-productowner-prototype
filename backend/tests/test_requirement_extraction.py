import unittest

import support  # noqa: F401
import llm_service
from constants import (ACCEPTANCE_CRITERION, ASSUMPTION, CHANGE_REQUEST, DEPENDENCY_CONSTRAINT, OPEN_QUESTION,
                       PROPOSED_STORY_SPECIFICATION, STORY_REFERENCE)
from document_processor import extract_document_text
from requirement_extractor import extract_requirements, flag_duplicates, parse_structured_requirements


class ExtractionOnChangedDocument(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = extract_document_text(str(support.CHANGED_DOC))
        cls.reqs = extract_requirements(cls.text)
        cls.by_id = {r["requirement_id"]: r for r in cls.reqs}

    def of(self, origin):
        return [r for r in self.reqs if r["origin"] == origin]

    def test_three_change_requests_with_ids(self):
        crs = self.of(CHANGE_REQUEST)
        self.assertEqual([r["parent_change_request"] for r in crs], ["CR-001", "CR-002", "CR-003"])

    def test_thresholds_and_conditions_preserved_verbatim(self):
        cr1 = self.of(CHANGE_REQUEST)[0]
        self.assertIn("below \u20ac500", cr1["source_text"])
        self.assertIn("without a separate fraud risk assessment", cr1["source_text"])
        self.assertEqual(cr1["category"], "BUSINESS_RULE")
        self.assertIn("Previously, all claims", cr1["change_from_current_behaviour"])

    def test_acceptance_criteria_linked_to_parent_change_request(self):
        criteria = [r for r in self.of(ACCEPTANCE_CRITERION) if r["parent_requirement_id"] == "REQ-007"]
        self.assertEqual(len(criteria), 5)
        for c in criteria:
            self.assertEqual(c["parent_change_request"], "CR-001")
            self.assertEqual(self.by_id[c["parent_requirement_id"]]["origin"], CHANGE_REQUEST)
        self.assertTrue(all(r["parent_requirement_id"] for r in self.of(ACCEPTANCE_CRITERION)))

    def test_acceptance_criteria_are_not_change_requests(self):
        self.assertEqual(len(self.of(CHANGE_REQUEST)), 3)

    def test_proposed_u7_is_a_specification_not_a_change_request(self):
        specs = self.of(PROPOSED_STORY_SPECIFICATION)
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0]["candidate_label"], "U7")
        self.assertNotEqual(specs[0]["origin"], CHANGE_REQUEST)
        children = [r for r in self.reqs if r["parent_requirement_id"] == specs[0]["requirement_id"]]
        self.assertEqual(sum(r["origin"] == ACCEPTANCE_CRITERION for r in children), 6)
        self.assertEqual(specs[0]["parent_change_request"], "CR-003")

    def test_open_questions_and_assumptions_are_separated(self):
        questions = self.of(OPEN_QUESTION)
        self.assertEqual(len(questions), 9)   # 8 numbered questions + 1 "must be confirmed" bullet
        self.assertTrue(any("separate Jira story or an extension of U4" in q["description"] for q in questions))
        assumption = self.of(ASSUMPTION)[0]
        self.assertIn("strictly less than", assumption["description"])
        self.assertTrue(assumption["related_open_question"])

    def test_open_questions_link_to_change_requests(self):
        q = next(r for r in self.of(OPEN_QUESTION) if "exactly" in r["description"])
        self.assertEqual(q["parent_change_request"], "CR-001")
        q8 = next(r for r in self.of(OPEN_QUESTION) if "extension of U4" in r["description"])
        self.assertEqual(q8["parent_change_request"], "CR-003")

    def test_dependency_constraints_and_table_rows(self):
        rows = [r for r in self.of(DEPENDENCY_CONSTRAINT) if r.get("table_row")]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["table_row"]["proposed"], "U2; U3 conditionally")
        self.assertEqual(rows[0]["parent_change_request"], "CR-001")

    def test_story_label_references_captured(self):
        refs = {r["story_label"]: r["story_title"] for r in self.of(STORY_REFERENCE)}
        self.assertEqual(refs["U3"], "Fraud Risk Assessment")
        self.assertEqual(len(refs), 6)

    def test_every_requirement_keeps_source_text_and_reference(self):
        for r in self.reqs:
            self.assertTrue(r["source_text"].strip(), r["requirement_id"])
            self.assertTrue(r["source"].strip(), r["requirement_id"])

    def test_no_destructive_merge_overlaps_are_flagged(self):
        reqs = [{"requirement_id": "REQ-001", "origin": ACCEPTANCE_CRITERION, "description": "Check the claim value.",
                 "possible_duplicate_of": [], "flags": [], "needs_review": False},
                {"requirement_id": "REQ-002", "origin": ACCEPTANCE_CRITERION, "description": "check  the claim value.",
                 "possible_duplicate_of": [], "flags": [], "needs_review": False},
                {"requirement_id": "REQ-003", "origin": ACCEPTANCE_CRITERION,
                 "description": "Check the claim value below 500.", "possible_duplicate_of": [], "flags": [],
                 "needs_review": False}]
        result = flag_duplicates(reqs)
        self.assertEqual(len(result), 3)
        self.assertEqual(result[1]["possible_duplicate_of"][0]["kind"], "EXACT_DUPLICATE")

    def test_scope_constraints_are_kept_but_not_requirements_of_stories(self):
        self.assertEqual(len([r for r in self.reqs if r["origin"] == "SCOPE_CONSTRAINT"]), 5)


class ExtractionVariants(unittest.TestCase):
    def test_pdf_style_text_without_markup(self):
        text = ("1. CR-007 \u2013 Example change\nBusiness requirement\nOrders above \u20ac1000 must be approved by a manager.\n"
                "Expected behaviour\n\u2022 Notify the manager.\n\u2022 Record the approval.\n"
                "2. Assumptions and open questions\n\u2022 Who approves on weekends?\n")
        reqs = parse_structured_requirements(text)
        origins = [r["origin"] for r in reqs]
        self.assertEqual(origins, [CHANGE_REQUEST, ACCEPTANCE_CRITERION, ACCEPTANCE_CRITERION, OPEN_QUESTION])
        self.assertEqual(reqs[1]["parent_change_request"], "CR-007")

    def test_inline_label_style_of_original_document(self):
        text = ("# 4. CR-001 \u2013 Low value\nChanged requirement: Claims below \u20ac500 may skip review.\n"
                "- Record which path was used.\n**x**\n")
        reqs = parse_structured_requirements(text)
        self.assertEqual(reqs[0]["origin"], CHANGE_REQUEST)
        self.assertEqual(reqs[1]["origin"], ACCEPTANCE_CRITERION)
        self.assertEqual(reqs[1]["parent_requirement_id"], reqs[0]["requirement_id"])

    def test_unstructured_document_falls_back_to_llm_and_verifies_quotes(self):
        doc = "The portal must lock accounts after five failed attempts.\n"
        restore = support.install(llm_service, lambda prompt, json_mode=False: (
            '{"requirements": [{"origin": "CHANGE_REQUEST", "category": "BUSINESS_RULE", '
            '"description": "Lock after five failures", "source_text": "lock accounts after five failed attempts", '
            '"source": "p1"}, {"origin": "BOGUS", "category": "X", "description": "z", "source_text": "z"}]}'))
        try:
            reqs = extract_requirements(doc)
        finally:
            restore()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["extraction_method"], "LLM")
        self.assertNotIn("SOURCE_TEXT_NOT_VERIFIED", reqs[0]["flags"])

    def test_empty_text_rejected(self):
        with self.assertRaises(ValueError):
            extract_requirements("   ")


if __name__ == "__main__":
    unittest.main()
