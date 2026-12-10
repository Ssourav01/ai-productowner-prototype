"""Regenerates sample_output/analysis_result_sample.json offline (fixture Jira + replayed model answers)."""
import contextlib
import io
import json
import tempfile
from pathlib import Path

import support
import llm_service

SUPPLEMENT = [
    {"dependent_key": "SDBP-2", "prerequisite_key": "U7", "change_type": "ADDED", "condition": "", "requirement_id": "REQ-029",
     "evidence_quote": "U7 is proposed because the baseline does not explicitly describe this additional verification stage.",
     "reason": "x", "confidence": 1.0},
    {"dependent_key": "U3", "prerequisite_key": "U7", "change_type": "ADDED", "condition": "", "requirement_id": "REQ-032",
     "evidence_quote": "U3 \u2013 Fraud Risk Assessment | U4 | U4, U7 | New dependency under CR-003", "reason": "x", "confidence": 1.0}]

if __name__ == "__main__":
    llm_service.generate_response = support.FakeLLM("qwen_replay", SUPPLEMENT)
    from analysis_pipeline import run_analysis_pipeline
    with contextlib.redirect_stdout(io.StringIO()):
        result = run_analysis_pipeline(str(support.CHANGED_DOC), jira_issues=support.jira_issues(),
                                       output_dir=tempfile.mkdtemp())
    data = json.loads(Path(result["output_file"]).read_text(encoding="utf-8"))
    data = {"_sample_note": "Produced offline by the test harness from fixture Jira issues and a REPLAY of the answers "
                            "qwen2.5:7b gave in a real run (it over-claims). It shows how the pipeline handles that "
                            "behaviour; it is not a fresh model run.", **data}
    target = support.BACKEND.parent / "sample_output" / "analysis_result_sample.json"
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print("written", target, data["status"])
