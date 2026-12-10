# Changelog

## 2nd repair (after the first real run)
Findings from a real run with qwen2.5:7b: the model over-claimed "functional change" for stories the document leaves
untouched, and the first release accepted model-only claims that had a real (but unrelated) quote.
* Reconciliation: model-only functional claims are discarded when the document names the affected stories; claims on
  prerequisite / unchanged stories are overruled by the document. Discarded claims are recorded as
  `model_disagreements`, never as proposals.
* Quotes must be verbatim inside one requirement and are attributed to it (multi-requirement blobs are rejected).
* Model confidence is capped at 0.9; best-match Jira text is no longer labelled `verified`.
* Proposals no longer contain acceptance criteria of unrelated change requests.
* Fixes: duplicate change request ids on candidates, `condition_rationale` now cites the requirement that stated the
  condition, boundary question shown first in blockers, noisy legacy `relationship_candidates` block removed from output.
* Tests: over-claiming model and an exact replay of the real run added (190 tests). `tests/make_sample_output.py`
  regenerates the sample output.

## Repair release

Root causes fixed
* Requirements were flat and had no origin; acceptance criteria, proposed U7 text, dependency statements and open
  questions were mixed together and the unresolved ones were silently dropped.
* The impact prompt demanded that a story's *current* description already contain the new behaviour, mapped uncertainty
  to NOT_AFFECTED, forced NOT_AFFECTED stories to cite no requirement and sent all requirements to a 7B model at once.
* Nothing checked the model against the document's own dependency statements, so clearly affected stories stayed "unaffected".
* Document labels (U1..U7) were never mapped to Jira issues, so dependency evidence could not be linked to stories.
* Unchanged baseline edges were returned inside `new_dependencies`; conditional edges and not-yet-created stories
  could not be represented; model-invented edges were accepted without evidence checks.
* Story generation read keys (`dependency_only_issues`, `uncertain_issues`) that no stage produced, and only DIRECT +
  FUNCTIONAL impacts were eligible, so everything produced zero proposals.
* The validator checked only IDs, and the pipeline returned COMPLETED / valid on structure alone. Failures raised
  exceptions and left an older result file looking current.

Changes
* New: `constants.py`, `json_utils.py`, `text_utils.py`, `story_alias_resolver.py`, `dependency_statements.py`, tests.
* Rewritten: `requirement_extractor.py`, `semantic_analyzer.py`, `change_detector.py`, `dependency_discovery.py`,
  `missing_story_analyzer.py`, `story_generator.py`, `consistency_validator.py`, `analysis_pipeline.py`.
* Modified: `config.py` (Ollama settings from `.env`), `llm_service.py` (`json_mode`, `LLMUnavailableError`),
  `document_processor.py` (heading levels, list markers, lazy PyMuPDF import), `dependency_graph.py`
  (reverse duplicates, cycle probe), `dependency_analyzer.py` (new classification names), `.env.example`, README, scripts.
* `jira_service.py` is unchanged (already read-only).
