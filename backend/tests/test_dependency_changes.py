import unittest

import support  # noqa: F401
import llm_service
from dependency_discovery import analyze_dependency_changes, discover_new_dependencies
from dependency_statements import extract_dependency_statements
from document_processor import extract_document_text
from requirement_extractor import extract_requirements
from story_alias_resolver import build_alias_map


def edges(records):
    return {(r["dependent"], r["prerequisite"]) for r in records}


class ClaimFlowDependencyChanges(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reqs = extract_requirements(extract_document_text(str(support.CHANGED_DOC)))
        cls.issues = support.jira_issues()
        cls.alias = build_alias_map(cls.reqs, cls.issues)

    def analyse(self, supplement=None):
        restore = support.install(llm_service, support.FakeLLM("good", supplement))
        try:
            return analyze_dependency_changes(self.reqs, self.issues, self.alias)
        finally:
            restore()

    def test_labels_map_to_jira_by_title_not_by_hardcoding(self):
        self.assertEqual({k: v["issue_key"] for k, v in self.alias["labels"].items()},
                         {"U1": "SDBP-2", "U2": "SDBP-3", "U3": "SDBP-4", "U4": "SDBP-5", "U5": "SDBP-6", "U6": "SDBP-7"})
        self.assertIn("U7", self.alias["candidates"])

    def test_new_dependencies(self):
        result = self.analyse()
        self.assertEqual(edges(result["proposed_new_dependencies"]), {("SDBP-6", "SDBP-3"), ("SDBP-4", "U7")})

    def test_u7_is_a_candidate_not_an_invented_jira_key(self):
        record = next(r for r in self.analyse()["proposed_new_dependencies"] if r["prerequisite"] == "U7")
        self.assertEqual(record["prerequisite_kind"], "CANDIDATE")
        self.assertTrue(record["target_is_new"])
        self.assertIsNone(record["target_issue_key"])
        self.assertEqual(record["target_story_candidate"], "U7")
        self.assertIn("high risk", record["condition"])
        self.assertTrue(record["blocking_open_questions"])      # U7 vs U4 boundary question

    def test_conditional_dependency_with_condition_and_rationale(self):
        cond = self.analyse()["proposed_conditional_dependencies"]
        self.assertEqual(edges(cond), {("SDBP-2", "SDBP-4")})
        self.assertIn("outside the automatic approval criteria", cond[0]["condition"])
        self.assertIn("conditional", cond[0]["condition_rationale"])
        self.assertTrue(cond[0]["baseline_edge_exists"])

    def test_unchanged_dependencies_are_separate_from_new(self):
        result = self.analyse()
        self.assertEqual(edges(result["unchanged_dependencies"]),
                         {("SDBP-2", "SDBP-3"), ("SDBP-4", "SDBP-5"), ("SDBP-6", "SDBP-5"), ("SDBP-6", "SDBP-7")})
        self.assertFalse(edges(result["unchanged_dependencies"]) & edges(result["proposed_new_dependencies"]))
        self.assertEqual(len(result["baseline_edges"]), 5)

    def test_legacy_new_dependencies_list_has_no_unchanged_edges(self):
        restore = support.install(llm_service, support.FakeLLM("good"))
        try:
            flat = discover_new_dependencies(self.reqs, self.issues)
        finally:
            restore()
        self.assertNotIn("UNCHANGED", {r["change_type"] for r in flat})
        self.assertNotIn(("SDBP-4", "SDBP-3"), edges(flat))

    def test_invented_sdbp4_to_sdbp3_is_rejected(self):
        cr1_ac = next(r for r in self.reqs if r["description"].startswith("Obtain the policy coverage decision before approving"))
        bad = [{"dependent_key": "SDBP-4", "prerequisite_key": "SDBP-3", "change_type": "ADDED", "condition": "",
                "requirement_id": cr1_ac["requirement_id"], "evidence_quote": "Obtain the policy coverage decision",
                "reason": "similar topic", "confidence": 0.9}]
        result = self.analyse(bad)
        self.assertNotIn(("SDBP-4", "SDBP-3"), edges(result["proposed_new_dependencies"]))
        self.assertIn("EVIDENCE_DOES_NOT_REFERENCE_BOTH_ENDPOINTS", [r["reason"] for r in result["rejected_proposals"]])

    def test_llm_suggestions_failing_validation_are_rejected(self):
        stmt = next(r for r in self.reqs if r["origin"] == "CHANGE_REQUEST")
        row = next(r for r in self.reqs if r.get("table_row") and r["table_row"]["dependent"].startswith("U1"))
        both = dict(requirement_id=row["requirement_id"], evidence_quote="U1 \u2013 Claim Approval | U2, U3")
        cases = {
            "UNKNOWN_OR_EPIC_PREREQUISITE_NO_INVENTED_ISSUES_ALLOWED": dict(prerequisite_key="SDBP-99"),
            "UNKNOWN_OR_EPIC_DEPENDENT": dict(dependent_key="SDBP-1"),
            "SELF_DEPENDENCY": dict(prerequisite_key="SDBP-2"),
            "EVIDENCE_QUOTE_NOT_FOUND_IN_REQUIREMENT": dict(evidence_quote="this text is not in the requirement"),
            "REVERSES_JIRA_BASELINE_DIRECTION": dict(dependent_key="SDBP-3", prerequisite_key="SDBP-2", **both),
            "ALREADY_IN_JIRA_BASELINE_NOT_NEW": dict(dependent_key="SDBP-2", prerequisite_key="SDBP-3", **both),
            "EVIDENCE_REQUIREMENT_MISSING_OR_NOT_CONFIRMED": dict(requirement_id="REQ-051"),
        }
        for reason, override in cases.items():
            item = {"dependent_key": "SDBP-2", "prerequisite_key": "SDBP-4", "change_type": "ADDED", "condition": "",
                    "requirement_id": stmt["requirement_id"], "evidence_quote": stmt["source_text"][:40],
                    "reason": "x", "confidence": 0.9}
            item.update(override)
            result = self.analyse([item])
            self.assertIn(reason, [r["reason"] for r in result["rejected_proposals"]], reason)

    def _supplement(self, text, item_overrides=None):
        extra = {"requirement_id": "REQ-900", "origin": "CHANGE_REQUEST", "category": "FUNCTIONAL",
                 "description": text, "source_text": text, "parent_change_request": "CR-002",
                 "parent_requirement_id": None}
        item = {"dependent_key": "SDBP-4", "prerequisite_key": "SDBP-7", "change_type": "ADDED", "condition": "",
                "requirement_id": "REQ-900", "evidence_quote": text[:45], "reason": "r", "confidence": 0.99}
        item.update(item_overrides or {})
        reqs = self.reqs + [extra]
        restore = support.install(llm_service, support.FakeLLM("good", [item]))
        try:
            return analyze_dependency_changes(reqs, self.issues, build_alias_map(reqs, self.issues))
        finally:
            restore()

    def test_well_evidenced_llm_supplement_is_accepted_but_capped_and_labelled(self):
        result = self._supplement("U3 cannot start before U6 has delivered contractor cost data.")
        record = next(r for r in result["proposed_new_dependencies"] if r["dependent"] == "SDBP-4" and r["prerequisite"] == "SDBP-7")
        self.assertEqual(record["source"], "LLM_VALIDATED")
        self.assertLessEqual(record["confidence"], 0.7)
        self.assertEqual(record["review_status"], "REQUIRES_PRODUCT_OWNER_REVIEW")

    def test_supplement_not_referencing_both_endpoints_is_rejected(self):
        result = self._supplement("U6 must wait for U7 results.", {"prerequisite_key": "SDBP-3"})
        self.assertIn("EVIDENCE_DOES_NOT_REFERENCE_BOTH_ENDPOINTS", [r["reason"] for r in result["rejected_proposals"]])

    def test_cycle_proposals_are_rejected(self):
        # U7 candidate is a dead end; build a cyclic LLM suggestion between existing stories instead
        stmt = next(r for r in self.reqs if r["origin"] == "CHANGE_REQUEST" and r["parent_change_request"] == "CR-001")
        extra = {"requirement_id": "REQ-901", "origin": "CHANGE_REQUEST", "category": "FUNCTIONAL",
                 "description": "U3 Fraud Risk Assessment needs U1 Claim Approval and Settlement Decision first.",
                 "source_text": "U3 Fraud Risk Assessment needs U1 Claim Approval and Settlement Decision first.",
                 "parent_change_request": "CR-001", "parent_requirement_id": None}
        item = {"dependent_key": "SDBP-4", "prerequisite_key": "SDBP-2", "change_type": "ADDED", "condition": "",
                "requirement_id": "REQ-901", "evidence_quote": "U3 Fraud Risk Assessment needs U1", "reason": "r",
                "confidence": 0.8}
        reqs = self.reqs + [extra]
        restore = support.install(llm_service, support.FakeLLM("good", [item]))
        try:
            result = analyze_dependency_changes(reqs, self.issues, build_alias_map(reqs, self.issues))
        finally:
            restore()
        reasons = [r["reason"] for r in result["rejected_proposals"]]
        self.assertTrue({"REVERSES_JIRA_BASELINE_DIRECTION", "WOULD_CREATE_CYCLE"} & set(reasons), reasons)
        self.assertFalse(result["cycles_after_proposals"])

    def test_invalid_llm_json_degrades_to_warning_not_invented_edges(self):
        restore = support.install(llm_service, lambda p, json_mode=False: "not json")
        try:
            result = analyze_dependency_changes(self.reqs, self.issues, self.alias)
        finally:
            restore()
        self.assertEqual(edges(result["proposed_new_dependencies"]), {("SDBP-6", "SDBP-3"), ("SDBP-4", "U7")})
        self.assertTrue(result["warnings"])

    def test_llm_unavailable_propagates(self):
        restore = support.install(llm_service, support.FakeLLM("unavailable"))
        try:
            with self.assertRaises(llm_service.LLMUnavailableError):
                analyze_dependency_changes(self.reqs, self.issues, self.alias)
        finally:
            restore()

    def test_nothing_is_applied_to_jira(self):
        for r in self.analyse()["proposed_new_dependencies"]:
            self.assertFalse(r["jira_write_performed"])
            if "proposed_jira_link" in r:
                self.assertFalse(r["proposed_jira_link"]["applied"])
                self.assertEqual(r["proposed_jira_link"], {**r["proposed_jira_link"], "outward_issue": r["prerequisite"],
                                                           "inward_issue": r["dependent"]})


class StatementParsing(unittest.TestCase):
    def alias(self):
        return {"labels": {"A1": {"issue_key": "X-1"}, "A2": {"issue_key": "X-2"}, "A3": {"issue_key": "X-3"}},
                "candidates": {}, "jira_keys": ["X-1", "X-2", "X-3"]}

    def req(self, text, cr="CR-1"):
        return [{"requirement_id": "REQ-1", "origin": "DEPENDENCY_CONSTRAINT", "description": text,
                 "source_text": text, "parent_change_request": cr}]

    def test_removal_sentence(self):
        s = extract_dependency_statements(self.req("A1 no longer requires A2."), self.alias())
        self.assertEqual((s[0]["dependent"]["id"], s[0]["prerequisite"]["id"], s[0]["change_type"]), ("X-1", "X-2", "REMOVED"))

    def test_gain_and_continue_sentences(self):
        s = extract_dependency_statements(self.req("A1 gains a new dependency on A3. A1 continues to depend on A2."), self.alias())
        kinds = {(x["prerequisite"]["id"], x["change_type"]) for x in s}
        self.assertEqual(kinds, {("X-3", "ADDED"), ("X-2", "UNCHANGED")})

    def test_unresolved_reference_is_kept_unresolved(self):
        s = extract_dependency_statements(self.req("A1 gains a new dependency on Z9."), self.alias())
        self.assertEqual(s[0]["prerequisite"]["kind"], "UNRESOLVED")


if __name__ == "__main__":
    unittest.main()
