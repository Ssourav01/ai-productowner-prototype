# Architecture and code flow

Entry point: `backend/analysis_pipeline.py` -> `run_analysis_pipeline(document_path)`.
Everything is read-only towards Jira. Each stage hands plain dicts/lists to the next one.

```
DOCX/PDF
  1 document_processor      text with structure markers (#, "- ", [TABLE])
  2 requirement_extractor   requirements with origin / parent / provenance
Jira (read only)
  3 jira_service            issues + links  ->  dependency_graph (A depends on B)
  4 story_alias_resolver    document labels (U1..) -> Jira keys; U7 -> candidate
  5 dependency_statements   explicit dependency statements -> structural roles
  6 semantic_analyzer       18 x (story, change request) LLM judgements + reconciliation
    change_detector         aggregate per story (most severe wins)
  7 dependency_discovery    new / removed / conditional / unchanged / awaiting / rejected
  8 missing_story_analyzer  candidate stories + duplicate / boundary checks
  9 story_generator         append-only patches and explicit blockers
 10 consistency_validator   cross-stage checks -> status
 11 analysis_pipeline       atomic JSON output (+ latest file, also for failures)
```

## 1-2. Text and requirements
`document_processor` keeps headings, list items and tables as markers. `requirement_extractor` parses that structure
(no LLM): change-request sections (`CR-n`), labelled blocks (business requirement / expected behaviour / potential
dependency impact), dependency tables, the proposed-story section, open questions and scope notes. Every record has
`origin`, `category`, verbatim `source_text`, `source` and links (`parent_change_request`, `parent_requirement_id`).
Open questions are linked to a change request by explicit CR id, story label, shared figure (e.g. EUR 500) or lexical
similarity (`link_basis` says which). Duplicates are flagged, never merged. The LLM is only a fallback for documents
without this structure.

## 3-5. Jira, labels and structural evidence
* `jira_service` fetches all issues of `JIRA_PROJECT_KEY` (search request only) and flattens ADF descriptions.
* `dependency_graph`: Jira "B blocks A" -> `A depends on B`; duplicate, reverse-duplicate, unknown-endpoint and cycle checks.
* `story_alias_resolver`: titles in the document's own story list are matched to Jira summaries at run time.
* `dependency_statements`: table rows and sentences ("gains a dependency on", "becomes conditional", "continues to
  depend on", "is required by", "no longer requires") become edges with a change type (ADDED / CONDITIONAL / REMOVED /
  UNCHANGED). From them each story gets a role per change request: `DEPENDENT_CHANGED`, `PREREQUISITE_CHANGED`,
  `UNCHANGED_PARTICIPANT`, or none.

## 6. Impact analysis (the core)
For every story x change request the model returns a classification, quotes and an explanation. The answer is then
reconciled (`reconcile_classification`) with the document:

| Structural role | Model says functional | Model says no change |
|---|---|---|
| dependent of a changed dependency | kept (corroborated) | overridden to DIRECT if domain vocabulary matches, else REVIEW_REQUIRED |
| prerequisite of a changed dependency | DEPENDENCY_ONLY (disagreement recorded) | DEPENDENCY_ONLY |
| unchanged participant | NO_FUNCTIONAL_CHANGE (disagreement recorded) | NO_FUNCTIONAL_CHANGE |
| no role, document names the affected stories | discarded -> NO_FUNCTIONAL_CHANGE (disagreement recorded) | NO_FUNCTIONAL_CHANGE (REVIEW if the story title is strongly in the change request) |
| no role, document has no dependency structure | kept only with verified quotes + shared vocabulary, else REVIEW_REQUIRED | kept |

An open question that asks whether a proposed capability is separate from an existing story forces REVIEW_REQUIRED for
that story. Quotes must be verbatim inside a single requirement; the evidence is attributed to that requirement, and
the change request statement is the fallback. The model's self-reported confidence is capped at 0.9.
Every assessment keeps `llm_classification`, the final `classification`, `classification_source`, and
`model_disagreement` / `model_suggestion`. `change_analysis.model_disagreements` lists all discarded model claims so a
reviewer can see them without them becoming proposals.

## 7. Dependency changes
Document-structure edges are primary evidence. Model-suggested edges are only supplements and must: cite an existing
confirmed requirement, quote it verbatim, mention both endpoints in that requirement, point the right way (not
reversing a Jira edge), not already exist (not "new"), and not create a cycle. Rejected suggestions are listed with a
reason. Conditions are stored with the requirement that stated them (`condition_requirement_id`).

## 8-9. Stories and proposals
Only capabilities the document specifies become candidates. A candidate with an open "separate story or extension?"
question is `BOUNDARY_UNRESOLVED` and is not created. Proposals are `APPEND_SECTION` patches (`applied: false`) built
from the change request's own acceptance criteria; stories needing clarification get a blocker with the open questions.

## 10-11. Validation and output
`consistency_validator` checks requirements, assessments, impacts, dependencies, missing stories and proposals against
each other (about 50 rules). `VALIDATION_FAILED` = contradictions; `NEEDS_PRODUCT_OWNER_REVIEW` = consistent but open
items remain; `COMPLETED` = nothing left to clarify; `ANALYSIS_FAILED` = a stage could not run. It checks
*consistency*, not *truth*: model over-claims are handled by the reconciliation above, and every result still needs a
human review. Files: `analysis_result_<run_id>.json` and `analysis_result.json` (always the latest run, also failures).
