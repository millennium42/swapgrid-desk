param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("dev", "test", "replay", "build", "smoke")]
    [string]$Task,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$TaskArguments
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot
$TaskRunner = Join-Path $PSScriptRoot "tasks.py"
$VirtualEnvPython = Join-Path $RepositoryRoot ".venv\Scripts\python.exe"

if (Test-Path -LiteralPath $VirtualEnvPython) {
    & $VirtualEnvPython $TaskRunner $Task @TaskArguments
} else {
    $Python = Get-Command python -ErrorAction SilentlyContinue
    if ($Python) {
        & $Python.Source $TaskRunner $Task @TaskArguments
    } else {
        $Launcher = Get-Command py -ErrorAction SilentlyContinue
        if (-not $Launcher) {
            throw "Python was not found. Install Python 3.10+ before running this task."
        }
        & $Launcher.Source -3 $TaskRunner $Task @TaskArguments
    }
}

exit $LASTEXITCODE
