param(
    [Parameter(Mandatory=$true)]
    [string]$DocumentPath
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
py -m pip install -r requirements.txt
py analysis_pipeline.py $DocumentPath
exit $LASTEXITCODE
