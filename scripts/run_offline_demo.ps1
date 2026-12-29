param(
    [string]$PythonExe = ".venv\Scripts\python.exe"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$oldPythonPath = $env:PYTHONPATH

Push-Location $root
try {
    $python = (Resolve-Path -LiteralPath $PythonExe).Path
    $env:PYTHONPATH = (Resolve-Path .\src).Path

    Write-Host "=== OFFLINE ROUTING COMPARISON ==="
    & $python -B -m aegis.apps.ops.evaluation.routing_comparison
    if ($LASTEXITCODE -ne 0) { throw "Routing comparison failed." }

    Write-Host "=== OFFLINE F04 FAULT ISOLATION ==="
    & $python -B -m aegis.apps.ops.evaluation.f04_robustness_experiment
    if ($LASTEXITCODE -ne 0) { throw "F04 robustness experiment failed." }

    Write-Host "Offline demonstrations finished. Inspect results; this is not final acceptance."
}
finally {
    $env:PYTHONPATH = $oldPythonPath
    Pop-Location
}
