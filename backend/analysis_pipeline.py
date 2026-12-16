"""End-to-end, read-only analysis pipeline. No Jira write operation exists in this project.

Stages: extract text -> extract requirements -> fetch Jira -> impact analysis -> dependency analysis ->
missing-story analysis -> story proposals -> cross-stage validation -> output.

Every run writes analysis_result_<run_id>.json AND overwrites analysis_result.json (the "latest" file), also when
the run fails, so a stale result from an earlier run can never be mistaken for the current one.
"""
import copy
import hashlib
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import config
from change_detector import detect_changes
from constants import STATUS_ANALYSIS_FAILED
from consistency_validator import validate_analysis
from dependency_analyzer import analyze_dependencies
from dependency_discovery import analyze_dependency_changes
from document_processor import extract_document_text
from jira_service import get_project_issues
from missing_story_analyzer import identify_missing_stories
from requirement_extractor import extract_requirements
from story_alias_resolver import build_alias_map
from story_generator import generate_story_proposals


def _atomic_json_write(payload, destination):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="analysis_", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _serialisable(result: dict) -> dict:
    """Avoid duplicating full assessments inside every impact."""
    out = copy.deepcopy(result)
    for impact in out.get("change_analysis", {}).get("impacts", []):
        impact["assessments"] = [a["assessment_id"] for a in impact.get("assessments", [])]
    for bucket in ("direct_impacts", "indirect_impacts", "dependency_only_impacts", "no_change_impacts",
                   "uncertain_impacts", "unaffected_impacts"):
        out.get("change_analysis", {})[bucket] = [i["issue_key"] for i in out.get("change_analysis", {}).get(bucket, [])]
    changes = out.get("dependency_analysis", {}).get("changes", {})
    changes.pop("alias_map", None)
    legacy = out.get("dependency_analysis", {})
    legacy.pop("relationship_candidates", None)          # generic "please review" rows; superseded by `changes`
    legacy.get("summary", {}).pop("dependency_review_candidates", None)
    return out


def _summary(change_analysis, changes, proposals, validation):
    return {
        "story_impacts": {i["issue_key"]: i["classification"] for i in change_analysis["impacts"]},
        "dependency_changes": changes["summary"],
        "proposals": proposals["summary"],
        "model_disagreements": len(change_analysis.get("model_disagreements", [])),
        "validation_status": validation["status"],
        "open_review_items": len(validation["review_items"]),
    }


def _report_progress(callback, stage, message, percent, completed=None, total=None):
    if callback is None:
        return

    event = {
        "stage": stage,
        "message": message,
        "percent": max(0, min(100, int(percent))),
    }
    if completed is not None:
        event["completed"] = completed
    if total is not None:
        event["total"] = total

    try:
        callback(event)
    except Exception as exc:
        # A display/progress callback must never interrupt the actual analysis.
        print(f"Progress display warning: {exc}")


def run_analysis_pipeline(document_path: str, jira_issues: list = None, output_dir=None,
                          progress_callback=None) -> dict:
    """Run the analysis. `jira_issues` (already processed Jira data) and `output_dir` exist for tests."""
    source = Path(document_path)
    if not source.is_file():
        raise FileNotFoundError(f"Input document not found: {source}")
    out_dir = Path(output_dir) if output_dir else config.PROCESSED_DATA_DIR
    run_id = str(uuid.uuid4())
    started_at = datetime.now(timezone.utc).isoformat()
    header = {"run_id": run_id, "started_at": started_at, "approval_status": "PENDING_PRODUCT_OWNER_REVIEW",
              "jira_write_enabled": config.JIRA_WRITE_ENABLED, "jira_write_performed": False,
              "source_document": {"filename": source.name, "file_type": source.suffix.lower(),
                                  "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}}
    stage = "start"
    try:
        stage = "document_extraction"
        _report_progress(progress_callback, stage, "Reading the requirements document...", 2)
        document_text = extract_document_text(str(source))

        stage = "requirement_extraction"
        _report_progress(progress_callback, stage, "Extracting requirements from the document...", 10)
        requirements = extract_requirements(document_text)
        if not requirements:
            raise ValueError("No requirements were extracted; analysis stopped.")

        stage = "jira_fetch"
        _report_progress(progress_callback, stage, "Retrieving Jira issues...", 20)
        issues = jira_issues if jira_issues is not None else get_project_issues()
        if not issues:
            raise ValueError("No Jira issues were returned; analysis stopped.")

        alias_map = build_alias_map(requirements, issues)

        stage = "impact_analysis"
        _report_progress(progress_callback, stage, "Starting story impact assessments...", 25)

        def report_semantic_progress(event):
            completed = event.get("completed", 0)
            total = event.get("total", 0)
            fraction = completed / total if total else 0
            percent = 25 + 35 * fraction
            _report_progress(
                progress_callback,
                "impact_analysis",
                event.get("message", "Assessing story impacts..."),
                percent,
                completed,
                total,
            )

        change_analysis = detect_changes(
            requirements, issues, alias_map=alias_map,
            progress_callback=report_semantic_progress
        )

        stage = "dependency_analysis"
        _report_progress(progress_callback, stage, "Analyzing dependencies...", 65)
        dependency_analysis = analyze_dependencies(change_analysis, issues)
        changes = analyze_dependency_changes(requirements, issues, alias_map=alias_map)
        dependency_analysis["changes"] = changes
        new_dependencies = changes["proposed_new_dependencies"]
        all_changes = (changes["proposed_new_dependencies"] + changes["proposed_conditional_dependencies"]
                       + changes["proposed_removed_dependencies"] + changes["awaiting_clarification"])

        stage = "missing_story_analysis"
        _report_progress(progress_callback, stage, "Checking for missing stories...", 75)
        missing_stories = identify_missing_stories(requirements, issues, all_changes, change_analysis, alias_map)

        stage = "story_proposals"
        _report_progress(progress_callback, stage, "Generating proposed stories...", 85)
        proposals = generate_story_proposals(requirements, issues, change_analysis, missing_stories, all_changes)

        stage = "validation"
        _report_progress(progress_callback, stage, "Validating the analysis results...", 95)
        validation = validate_analysis(requirements, issues, change_analysis, dependency_analysis,
                                       new_dependencies, missing_stories, proposals)
        result = dict(header)
        result.update({
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "status": validation["status"],
            "jira_project_key": config.JIRA_PROJECT_KEY,
            "jira_issues_analyzed": len(issues),
            "summary": _summary(change_analysis, changes, proposals, validation),
            "story_alias_map": {"labels": alias_map["labels"], "candidates": alias_map["candidates"],
                                "ambiguous_labels": alias_map["ambiguous_labels"],
                                "unmapped_labels": alias_map["unmapped_labels"]},
            "requirements": requirements,
            "change_analysis": change_analysis,
            "dependency_analysis": dependency_analysis,
            "new_dependencies": new_dependencies,
            "missing_stories": missing_stories,
            "story_proposals": proposals,
            "validation": validation,
        })
    except Exception as exc:  # any failure yields an explicit ANALYSIS_FAILED result, never a stale or partial one
        result = dict(header)
        result.update({"completed_at": datetime.now(timezone.utc).isoformat(), "status": STATUS_ANALYSIS_FAILED,
                       "failed_stage": stage, "error_type": type(exc).__name__, "error": str(exc),
                       "validation": {"is_valid": False, "status": STATUS_ANALYSIS_FAILED,
                                      "errors": [f"{stage}: {exc}"], "warnings": [], "review_items": []}})
    if result.get("status") == STATUS_ANALYSIS_FAILED:
        _report_progress(
            progress_callback, stage,
            f"Analysis stopped during {stage}: {result.get('error', 'Unknown error')}", 100
        )
    else:
        _report_progress(progress_callback, "complete", "Analysis completed successfully.", 100)

    payload = _serialisable(result)
    destination = out_dir / f"analysis_result_{run_id}.json" 
    _atomic_json_write(payload, destination)
    _atomic_json_write(payload, out_dir / "analysis_result.json")
    result["output_file"] = str(destination)
    print(f"\nAnalysis status: {result['status']}")
    print(f"Result saved to: {destination}")
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Analyse a requirements change against Jira (read-only).")
    parser.add_argument("document", help="Path to a PDF or DOCX requirements document")
    args = parser.parse_args()
    outcome = run_analysis_pipeline(args.document)
    sys.exit(1 if outcome["status"] in {"ANALYSIS_FAILED", "VALIDATION_FAILED"} else 0)
