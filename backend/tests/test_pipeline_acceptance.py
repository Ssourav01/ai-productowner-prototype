"""End-to-end acceptance tests for the supplied ClaimFlow scenario (no live Jira, no live Ollama)."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401
import analysis_pipeline
import config
import llm_service
import story_generator


def edges(records):
    return {(r["dependent"], r["prerequisite"]) for r in records}


class Scenario(unittest.TestCase):
    """Run the pipeline once per model behaviour and check the same acceptance expectations."""
    results = {}

    @classmethod
    def run_pipeline(cls, mode):
        if mode not in cls.results:
            out = Path(tempfile.mkdtemp())
            restore = support.install(llm_service, support.FakeLLM(mode))
            try:
                result = analysis_pipeline.run_analysis_pipeline(
                    str(support.CHANGED_DOC), jira_issues=support.jira_issues(), output_dir=out)
            finally:
                restore()
            cls.results[mode] = (result, out)
        return cls.results[mode]


class AcceptanceExpectations:
    mode = None

    def setUp(self):
        self.result, self.out = Scenario.run_pipeline(self.mode)

    def test_status_is_review_not_completed_and_valid(self):
        self.assertEqual(self.result["status"], "NEEDS_PRODUCT_OWNER_REVIEW")
        self.assertTrue(self.result["validation"]["is_valid"])
        self.assertEqual(self.result["validation"]["errors"], [])
        self.assertEqual(self.result["approval_status"], "PENDING_PRODUCT_OWNER_REVIEW")

    def test_expected_existing_story_impact(self):
        c = self.result["summary"]["story_impacts"]
        self.assertEqual((c["SDBP-2"], c["SDBP-4"], c["SDBP-6"]), ("DIRECT_FUNCTIONAL_CHANGE",) * 3)
        self.assertIn(c["SDBP-3"], {"NO_FUNCTIONAL_CHANGE", "DEPENDENCY_ONLY"})
        self.assertIn(c["SDBP-7"], {"NO_FUNCTIONAL_CHANGE", "DEPENDENCY_ONLY"})
        self.assertEqual(c["SDBP-5"], "REVIEW_REQUIRED")
        self.assertNotIn("SDBP-1", c)                         # Epic is context only

    def test_dependency_outcomes(self):
        d = self.result["dependency_analysis"]["changes"]
        self.assertEqual(edges(d["proposed_new_dependencies"]), {("SDBP-6", "SDBP-3"), ("SDBP-4", "U7")})
        self.assertEqual(edges(d["proposed_conditional_dependencies"]), {("SDBP-2", "SDBP-4")})
        self.assertEqual(edges(d["proposed_removed_dependencies"]), set())
        self.assertEqual(edges(d["unchanged_dependencies"]),
                         {("SDBP-2", "SDBP-3"), ("SDBP-4", "SDBP-5"), ("SDBP-6", "SDBP-5"), ("SDBP-6", "SDBP-7")})
        self.assertNotIn(("SDBP-4", "SDBP-3"), edges(d["proposed_new_dependencies"]) | edges(d["unchanged_dependencies"]))

    def test_new_dependencies_collection_holds_only_genuinely_new_edges(self):
        self.assertEqual(edges(self.result["new_dependencies"]), {("SDBP-6", "SDBP-3"), ("SDBP-4", "U7")})
        self.assertTrue(all(r["change_type"] == "ADDED" for r in self.result["new_dependencies"]))

    def test_u7_not_created_and_boundary_flagged(self):
        u7 = self.result["missing_stories"][0]
        self.assertEqual((u7["candidate_id"], u7["status"], u7["creates_new_story"]), ("U7", "BOUNDARY_UNRESOLVED", False))
        self.assertEqual(self.result["story_proposals"]["new_stories"], [])
        self.assertEqual(self.result["story_proposals"]["deferred_candidates"][0]["candidate_id"], "U7")

    def test_proposals_for_all_affected_stories_and_blocker_for_review_story(self):
        p = self.result["story_proposals"]
        self.assertEqual({u["issue_key"] for u in p["updated_stories"]}, {"SDBP-2", "SDBP-4", "SDBP-6"})
        self.assertEqual({b["issue_key"] for b in p["blocked_proposals"]}, {"SDBP-5"})

    def test_proposal_for_sdbp2_contains_only_cr001_content(self):
        u = next(x for x in self.result["story_proposals"]["updated_stories"] if x["issue_key"] == "SDBP-2")
        self.assertEqual(u["parent_change_requests"], ["CR-001"])
        self.assertEqual(len(u["acceptance_criteria"]), 5)
        self.assertNotIn("repair assignment", u["description_patch"]["section_text"])

    def test_no_proposal_or_blocker_for_untouched_stories(self):
        p = self.result["story_proposals"]
        touched = {u["issue_key"] for u in p["updated_stories"]} | {b["issue_key"] for b in p["blocked_proposals"]}
        self.assertFalse(touched & {"SDBP-3", "SDBP-7"})

    def test_sdbp5_blocker_names_the_real_reason(self):
        blocker = next(b for b in self.result["story_proposals"]["blocked_proposals"] if b["issue_key"] == "SDBP-5")
        self.assertEqual(blocker["blocking_open_questions"], ["REQ-051"])
        self.assertIn("separate", blocker["blocker"])

    def test_condition_rationale_cites_the_requirement_that_stated_the_condition(self):
        u7 = next(r for r in self.result["new_dependencies"] if r["prerequisite"] == "U7")
        self.assertEqual(u7["condition_requirement_id"], "REQ-042")
        self.assertIn("high risk", u7["condition_rationale"])

    def test_candidate_change_requests_are_unique_and_noisy_legacy_block_removed(self):
        self.assertEqual(self.result["missing_stories"][0]["parent_change_requests"], ["CR-003"])
        saved = json.loads(Path(self.result["output_file"]).read_text(encoding="utf-8"))
        self.assertNotIn("relationship_candidates", saved["dependency_analysis"])

    def test_open_questions_remain_visible(self):
        self.assertTrue(any("open question" in x for x in self.result["validation"]["review_items"]))
        self.assertTrue(any("U7" in x for x in self.result["validation"]["review_items"]))

    def test_traceability_every_assessment_cites_a_change_request(self):
        reqs = {r["requirement_id"]: r for r in self.result["requirements"]}
        for a in self.result["change_analysis"]["assessments"]:
            self.assertEqual(reqs[a["requirement_id"]]["origin"], "CHANGE_REQUEST")
            self.assertEqual(reqs[a["requirement_id"]]["parent_change_request"], a["parent_change_request"])

    def test_no_jira_write_anywhere(self):
        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in {"jira_write_performed", "applied"}:
                        self.assertIs(value, False, key)
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)
        walk(self.result)
        self.assertFalse(self.result["jira_write_enabled"])

    def test_output_files_written_atomically_and_loadable(self):
        run_file = Path(self.result["output_file"])
        latest = self.out / "analysis_result.json"
        self.assertTrue(run_file.is_file() and latest.is_file())
        self.assertEqual(json.loads(run_file.read_text(encoding="utf-8"))["run_id"], self.result["run_id"])
        self.assertEqual(json.loads(latest.read_text(encoding="utf-8"))["run_id"], self.result["run_id"])
        self.assertEqual(list(self.out.glob("*.tmp")), [])


class GoodModel(AcceptanceExpectations, unittest.TestCase):
    mode = "good"


class ModelThatSaysEverythingIsUnaffected(AcceptanceExpectations, unittest.TestCase):
    """Regression for the reported defect: NOT_AFFECTED for SDBP-2/4/6 and empty proposals."""
    mode = "bad"


class ModelThatOverClaimsEverywhere(AcceptanceExpectations, unittest.TestCase):
    """Regression: a model that answers 'direct change' for every story must not create false proposals."""
    mode = "overclaim"

    def test_disagreements_are_recorded_not_hidden(self):
        d = self.result["change_analysis"]["model_disagreements"]
        self.assertGreaterEqual(len(d), 8)
        self.assertTrue(any(x["assessment_id"] == "SDBP-3/CR-003" and
                            x["source"] == "UNCORROBORATED_MODEL_CLAIM_DISCARDED" for x in d))
        self.assertTrue(any("recorded, no proposal made" in w for w in self.result["validation"]["warnings"]))


class RealQwenReplay(AcceptanceExpectations, unittest.TestCase):
    """Regression built from the real run: qwen said SDBP-3 INDIRECT, SDBP-7 and SDBP-5 DIRECT, SDBP-2 DIRECT for CR-002."""
    mode = "qwen_replay"

    def test_the_reported_false_positives_are_gone(self):
        c = self.result["summary"]["story_impacts"]
        self.assertEqual(c["SDBP-3"], "DEPENDENCY_ONLY")          # was INDIRECT_FUNCTIONAL_CHANGE
        self.assertEqual(c["SDBP-7"], "NO_FUNCTIONAL_CHANGE")     # was REVIEW_REQUIRED
        self.assertEqual(self.result["story_proposals"]["summary"]["updates"], 3)      # was 4
        self.assertEqual(self.result["story_proposals"]["summary"]["blocked"], 1)      # was 2
        ids = {d["assessment_id"] for d in self.result["change_analysis"]["model_disagreements"]}
        self.assertTrue({"SDBP-3/CR-003", "SDBP-7/CR-002", "SDBP-2/CR-002"} <= ids)

    def test_model_confidence_never_reported_as_certainty(self):
        self.assertTrue(all(a["confidence"] <= 0.9 for a in self.result["change_analysis"]["assessments"]))


class FailureHandling(unittest.TestCase):
    def run_with(self, llm, out, **kwargs):
        restore = support.install(llm_service, llm)
        try:
            return analysis_pipeline.run_analysis_pipeline(str(support.CHANGED_DOC), jira_issues=support.jira_issues(),
                                                           output_dir=out, **kwargs)
        finally:
            restore()

    def test_unavailable_model_gives_analysis_failed_and_replaces_stale_latest_file(self):
        out = Path(tempfile.mkdtemp())
        (out / "analysis_result.json").write_text(json.dumps({"status": "COMPLETED", "run_id": "STALE"}), encoding="utf-8")
        result = self.run_with(support.FakeLLM("unavailable"), out)
        self.assertEqual(result["status"], "ANALYSIS_FAILED")
        self.assertFalse(result["validation"]["is_valid"])
        latest = json.loads((out / "analysis_result.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["status"], "ANALYSIS_FAILED")
        self.assertNotEqual(latest["run_id"], "STALE")
        self.assertEqual(latest["failed_stage"], "impact_analysis")
        self.assertNotIn("change_analysis", latest)          # nothing partial that could be mistaken for a result

    def test_every_run_gets_a_unique_output_file(self):
        out = Path(tempfile.mkdtemp())
        a = self.run_with(support.FakeLLM("good"), out)
        b = self.run_with(support.FakeLLM("good"), out)
        self.assertNotEqual(a["output_file"], b["output_file"])
        self.assertEqual(len(list(out.glob("analysis_result_*.json"))), 2)

    def test_semantic_failure_is_not_reported_as_valid(self):
        out = Path(tempfile.mkdtemp())
        result = self.run_with(support.FakeLLM("garbage"), out)
        self.assertNotEqual(result["status"], "COMPLETED")
        statuses = {i["classification"] for i in result["change_analysis"]["impacts"]}
        self.assertIn("UNCERTAIN", statuses)

    def test_validation_failure_yields_validation_failed_status(self):
        out = Path(tempfile.mkdtemp())
        real = story_generator.generate_story_proposals

        def lossy(*args, **kwargs):
            proposals = real(*args, **kwargs)
            proposals["updated_stories"] = []        # the original defect: affected stories without proposals
            return proposals

        with mock.patch.object(analysis_pipeline, "generate_story_proposals", lossy):
            result = self.run_with(support.FakeLLM("good"), out)
        self.assertEqual(result["status"], "VALIDATION_FAILED")
        self.assertFalse(result["validation"]["is_valid"])
        self.assertIn("FUNCTIONAL_IMPACT_WITHOUT_PROPOSAL", {d["code"] for d in result["validation"]["error_details"]})

    def test_missing_input_document(self):
        with self.assertRaises(FileNotFoundError):
            analysis_pipeline.run_analysis_pipeline("does_not_exist.docx", jira_issues=[], output_dir=tempfile.mkdtemp())

    def test_unsupported_document_type_is_a_reported_failure(self):
        out = Path(tempfile.mkdtemp())
        bad = out / "notes.txt"
        bad.write_text("hello")
        result = analysis_pipeline.run_analysis_pipeline(str(bad), jira_issues=support.jira_issues(), output_dir=out)
        self.assertEqual((result["status"], result["failed_stage"]), ("ANALYSIS_FAILED", "document_extraction"))

    def test_no_jira_issues_is_a_reported_failure(self):
        out = Path(tempfile.mkdtemp())
        restore = support.install(llm_service, support.FakeLLM("good"))
        try:
            with mock.patch.object(analysis_pipeline, "get_project_issues", return_value=[]):
                result = analysis_pipeline.run_analysis_pipeline(str(support.CHANGED_DOC), output_dir=out)
        finally:
            restore()
        self.assertEqual((result["status"], result["failed_stage"]), ("ANALYSIS_FAILED", "jira_fetch"))


class ReadOnlySafetyAndNoHardcoding(unittest.TestCase):
    PRODUCTION = [p for p in support.BACKEND.glob("*.py")]

    def test_no_jira_write_calls_exist_in_production_code(self):
        for path in self.PRODUCTION:
            source = path.read_text(encoding="utf-8")
            self.assertNotRegex(source, r"requests\.(put|delete|patch)\(", path.name)
            self.assertNotRegex(source, r"(?i)/rest/api/\d+/(issueLink|issue\b)|/transitions|createmeta", path.name)
        jira = (support.BACKEND / "jira_service.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"requests\.(\w+)\(", jira), ["post"])
        self.assertIn("/search/jql", jira)

    def test_jira_write_switch_is_off(self):
        self.assertIs(config.JIRA_WRITE_ENABLED, False)

    def test_jira_service_makes_only_read_search_requests(self):
        import jira_service
        calls = []

        class Resp:
            def raise_for_status(self): pass
            def json(self): return {"issues": support.raw_jira_issues()}

        with mock.patch.object(config, "JIRA_BASE_URL", "https://x.invalid"), \
                mock.patch.object(jira_service, "JIRA_BASE_URL", "https://x.invalid"), \
                mock.patch.object(jira_service, "JIRA_EMAIL", "a@b.c"), mock.patch.object(jira_service, "JIRA_API_TOKEN", "t"), \
                mock.patch.object(jira_service, "JIRA_PROJECT_KEY", "ANY"), \
                mock.patch.object(config, "JIRA_EMAIL", "a@b.c"), mock.patch.object(config, "JIRA_API_TOKEN", "t"), \
                mock.patch.object(config, "JIRA_PROJECT_KEY", "ANY"), \
                mock.patch.object(jira_service.requests, "post", side_effect=lambda url, **kw: calls.append((url, kw)) or Resp()):
            issues = jira_service.get_project_issues()
        self.assertEqual(len(issues), 7)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][0].endswith("/rest/api/3/search/jql"))
        self.assertIn('project = "ANY"', calls[0][1]["json"]["jql"])      # key comes from configuration

    def test_no_scenario_identifiers_hardcoded_in_production_code(self):
        for path in self.PRODUCTION:
            source = path.read_text(encoding="utf-8")
            self.assertNotRegex(source, r"SDBP", path.name)
            self.assertNotRegex(source, r"claimflow", path.name) if path.name != "analysis_pipeline.py" else None

    def test_jira_key_and_model_come_from_configuration(self):
        self.assertTrue(hasattr(config, "JIRA_PROJECT_KEY"))
        self.assertEqual(llm_service.MODEL_NAME, config.OLLAMA_MODEL)
        self.assertEqual(llm_service.OLLAMA_URL, config.OLLAMA_BASE_URL + "/api/generate")

    def test_only_local_ollama_is_used(self):
        for path in self.PRODUCTION:
            self.assertNotRegex(path.read_text(encoding="utf-8").lower(), r"(import|from)\s+(openai|anthropic)|api\.openai\.com|api\.anthropic\.com", path.name)


if __name__ == "__main__":
    unittest.main()
