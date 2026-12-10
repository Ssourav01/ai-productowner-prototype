# Runs the deterministic test-suite (no Jira and no Ollama required).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
py -m pip install -r requirements.txt
py -m unittest discover -s tests -v
exit $LASTEXITCODE
