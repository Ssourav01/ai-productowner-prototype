# AI Requirements Change Impact Analyzer (ClaimFlow)

Analyses a changed business-requirements document (DOCX or PDF) against the existing Jira issues of one project and
produces **proposals for Product Owner review**. It uses a local Ollama model only (`qwen2.5:7b`) and is strictly
**read-only towards Jira**: there is no code path that creates, updates or links issues.

See `ARCHITECTURE.md` for the detailed code flow and the reconciliation rules.

## Pipeline

1. Extract text (DOCX/PDF) and parse requirements **with origin and provenance** (`requirement_extractor.py`).
2. Fetch every issue of the configured Jira project (`jira_service.py`, project key from `.env`).
3. Map document labels (e.g. `U3`) to Jira issues by title, at run time (`story_alias_resolver.py`).
4. Impact analysis: every story x every change request, LLM judgement reconciled with deterministic evidence
   (`semantic_analyzer.py`, `change_detector.py`).
5. Dependency analysis: baseline / unchanged / new / removed / conditional / awaiting clarification
   (`dependency_statements.py`, `dependency_discovery.py`, `dependency_graph.py`, `dependency_analyzer.py`).
6. Missing-story candidates with duplicate detection (`missing_story_analyzer.py`).
7. Story proposals as append-only patches (`story_generator.py`).
8. Cross-stage validation (`consistency_validator.py`) and atomic JSON output (`analysis_pipeline.py`).

## Setup and run (Windows PowerShell, no virtual environment needed)

```powershell
# 1. Ollama: install it, then
ollama pull qwen2.5:7b
ollama serve            # skip if Ollama already runs as a service

# 2. Dependencies and configuration (from the backend folder)
cd claimflow_ai_project\backend
py -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env            # JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, JIRA_PROJECT_KEY

# 3. Run the analysis
py analysis_pipeline.py "..\..\ClaimFlow_Changed_Business_Requirements.docx"
#   or: .\run_pipeline.ps1 -DocumentPath "..\..\ClaimFlow_Changed_Business_Requirements.docx"
```

Results: `data\processed\analysis_result_<run_id>.json` (one file per run) and `data\processed\analysis_result.json`
(always the most recent run, **including failed runs**, so a stale result can never be mistaken for a current one).
The process exit code is 1 for `ANALYSIS_FAILED` and `VALIDATION_FAILED`.

## Tests

```powershell
py -m unittest discover -s tests -v          # deterministic: no Jira, no Ollama
.\run_tests.ps1                              # same, with dependency install

# optional integration test against your local Ollama (still no Jira access)
$env:RUN_OLLAMA_INTEGRATION = "1"
py -m unittest discover -s tests -p "test_integration_ollama.py" -v
```

The tests are plain `unittest` (pytest should also work: `py -m pip install -r requirements-dev.txt; py -m pytest`; this was not run in the build environment, where pytest could not be installed).
`tests\support.py` holds Jira fixtures (shaped like Jira REST responses) and scripted fake models. Fixtures are test
data only; production code contains no ClaimFlow issue IDs, requirement IDs or dependency catalogues.

## Result statuses

| Status | Meaning |
|---|---|
| `COMPLETED` | Internally consistent and nothing needs Product Owner clarification (rare: documents normally contain open questions). |
| `NEEDS_PRODUCT_OWNER_REVIEW` | Consistent (`is_valid = true`), but open questions, review-required stories, unresolved candidates or conditions remain. |
| `VALIDATION_FAILED` | The stages contradict each other or a claim is unsupported (`is_valid = false`). See `validation.error_details`. |
| `ANALYSIS_FAILED` | A stage could not run (e.g. Ollama or Jira unreachable). `failed_stage` and `error` are recorded; no partial analysis is emitted. |

## Key design rules

* **Direction:** `A DEPENDS_ON B` means A needs B first. Jira `B blocks A` => `A depends on B`. `relates to` and Epic
  membership are never dependencies.
* **Requirements carry an origin:** `CHANGE_REQUEST`, `ACCEPTANCE_CRITERION` (linked to its parent change request),
  `PROPOSED_STORY_SPECIFICATION`, `DEPENDENCY_CONSTRAINT`, `ASSUMPTION`, `OPEN_QUESTION`, `SCOPE_CONSTRAINT`. Source text is kept
  verbatim; duplicates are flagged, never deleted.
* **Impact classes:** `DIRECT_FUNCTIONAL_CHANGE`, `INDIRECT_FUNCTIONAL_CHANGE`, `DEPENDENCY_ONLY`, `NO_FUNCTIONAL_CHANGE`,
  `UNCERTAIN`, `REVIEW_REQUIRED`. Uncertainty is never collapsed into "not affected".
* **Model over-claims are neutralised, not hidden:** claims the document does not support are listed under
  `change_analysis.model_disagreements` and as warnings; they never become proposals.
* **The model is an assistant, not the source of truth.** Its answer is reconciled with the document's explicit
  dependency statements, verified quotes and open questions (see `reconcile_classification`). Every assessment records
  `llm_classification`, the final `classification` and the `classification_source`.
* **Dependency collections are separate:** `unchanged_dependencies`, `proposed_new_dependencies`,
  `proposed_removed_dependencies`, `proposed_conditional_dependencies`, `awaiting_clarification`, `rejected_proposals`.
  Top-level `new_dependencies` contains only genuinely new edges. Model-suggested edges must pass quote, endpoint,
  direction, baseline and cycle checks. A not-yet-created story is referenced by its candidate id (e.g. `U7`), never an
  invented Jira key.
* **Proposals never overwrite:** each update is an `APPEND_SECTION` patch with `applied: false`; the existing
  description is preserved verbatim.
* **Conditions:** a plain Jira "blocks" link cannot express a condition, so conditions and their rationale are stored as
  dependency metadata.

## Limitations

* The structural parser targets documents with change-request headings (`CR-<n>`), labelled blocks, bullet lists and an
  optional dependency table. Other layouts fall back to LLM extraction, which is weaker (all such items are flagged for
  review). Scanned PDFs (OCR) are not supported. PDF layout detection is heuristic.
* Matching of document labels (`U1`...) to Jira issues uses title similarity; ambiguous or unmatched labels are reported
  (`story_alias_map`), never guessed.
* Missing-story analysis only reports capabilities the document itself specifies. It does not let the model invent new
  stories.
* Open business questions are surfaced, not answered. Thresholds, low-risk criteria, coverage statuses and the U4/U7
  boundary need Product Owner decisions.
* The deterministic tests use scripted fake models. They prove the pipeline logic, not the quality of `qwen2.5:7b`; use the
  optional integration test and review a real run.
* This is a prototype. Every proposal requires human review; no approval/apply action is implemented.
