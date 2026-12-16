# Requirement Change Impact Analyzer — Milestone 1

A small, runnable academic prototype for an AI-assisted requirements-change impact project.

**Status:** Non-AI reference baseline (lexical text matching + existing dependency links).
This is intentional: it lets us test traceability before adding model complexity.

## Quick start — Windows 11 PowerShell

Install Python 3.11 or newer, then open PowerShell inside this folder.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run streamlit_app.py
```

Open the local URL displayed by Streamlit (usually http://localhost:8501).
No Jira credentials, GitHub token, Docker, database server or LLM are needed.
The virtual environment can be used without activating it, avoiding PowerShell
script-execution-policy issues.

## Run tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

## Demonstration scenario

- Original: `Checkout must support credit card payments.`
- Updated: `Checkout must support credit card and PayPal payments.`
- Click **Analyze potential impact**.
- Inspect candidate tickets, their component names, and the recorded dependency paths.
- Change the scenario and observe how candidate results differ.

All tickets are fictional and stored in `data/sample_issues.json`.
`depends_on` means *this ticket depends on another ticket*. The graph is
oriented dependency -> dependent for downstream impact tracing.

### How the baseline works

1. Compare original and updated requirement tokens.
2. Rank ticket descriptions by lexical token overlap with the updated requirement.
3. Select the top three text matches above a simple threshold.
4. Follow documented `depends_on` links one step downstream using NetworkX.
5. Display candidates with evidence, clearly distinguished by origin.

This baseline **cannot understand synonyms, infer undocumented links, or
confirm that any ticket actually requires editing**. Its similarity values
are not calibrated probabilities or confidence scores.

## Planned milestones

- **Milestone 2:** Replace lexical matching with local FastEmbed semantic
  retrieval. Compare predicted impact tickets against manually prepared ground truth.
- **Milestone 3:** Read-only Jira Cloud import using the *current* search endpoint
  `/rest/api/3/search/jql`, pagination and authorized API token credentials.
  Keep credentials outside version control. Normalize Jira issue descriptions,
  components, and typed issue links into the existing schema.
- **Milestone 4:** Optional local Ollama + small Qwen model to produce
  evidence-grounded explanations; always retain a no-LLM fallback.
- **Milestone 5:** Optional SQLite for report history; PostgreSQL only when
  shared persistence becomes a real requirement. Add evaluation with precision,
  recall and F1, plus a demo script and controlled test scenarios.

## GitHub

Commit this code to the team's **existing** repository after running it.
Do not push Jira API tokens or `.streamlit/secrets.toml`.

### Suggested responsibilities

- Team member A: Jira demo dataset and API importer.
- Team member B: semantic search, graph traceability and evaluation.
- Team member C: Streamlit UI, tests and documentation.

## Suggested architecture

```text
Current: sample_issues.json -> baseline matcher -> NetworkX -> Streamlit report
Later:   Jira Cloud API -> normalized tickets -> FastEmbed -> NetworkX
                               -> Ollama explanations (optional) -> Streamlit
```

## Cost

All required software is open source or available without a license payment.
Local execution does not require paid hosting or API calls. Free hosted services
have quotas and reliability constraints; full local demonstration is the fallback.
