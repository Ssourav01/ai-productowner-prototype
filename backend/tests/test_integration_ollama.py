"""Optional integration test against a real local Ollama server.

Skipped unless RUN_OLLAMA_INTEGRATION=1 and the server answers. It never contacts Jira (fixture issues are used)
and it asserts only the properties that must hold regardless of model quality.
PowerShell:  $env:RUN_OLLAMA_INTEGRATION = "1"; py -m unittest discover -s tests -p "test_integration_ollama.py" -v
"""
import os
import tempfile
import unittest

import requests

import support  # noqa: F401
import analysis_pipeline
import config


def _ollama_ready():
    if os.getenv("RUN_OLLAMA_INTEGRATION") != "1":
        return False
    try:
        tags = requests.get(config.OLLAMA_BASE_URL + "/api/tags", timeout=3).json()
        return any(m.get("name", "").startswith(config.OLLAMA_MODEL.split(":")[0]) for m in tags.get("models", []))
    except Exception:
        return False


@unittest.skipUnless(_ollama_ready(), "Set RUN_OLLAMA_INTEGRATION=1 and start Ollama with the configured model.")
class OllamaIntegration(unittest.TestCase):
    def test_changed_requirements_end_to_end(self):
        result = analysis_pipeline.run_analysis_pipeline(str(support.CHANGED_DOC), jira_issues=support.jira_issues(),
                                                         output_dir=tempfile.mkdtemp())
        self.assertIn(result["status"], {"NEEDS_PRODUCT_OWNER_REVIEW", "COMPLETED", "VALIDATION_FAILED"})
        self.assertNotEqual(result["status"], "ANALYSIS_FAILED", result.get("error"))
        classes = result["summary"]["story_impacts"]
        self.assertEqual(classes["SDBP-2"], "DIRECT_FUNCTIONAL_CHANGE")
        self.assertEqual(classes["SDBP-6"], "DIRECT_FUNCTIONAL_CHANGE")
        self.assertEqual(classes["SDBP-4"], "DIRECT_FUNCTIONAL_CHANGE")
        self.assertFalse(result["jira_write_performed"])


if __name__ == "__main__":
    unittest.main()
