$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Create .venv and install requirements as described in README.md.' }
Push-Location $PSScriptRoot
try {
    $sources = @('feed_scheduling_dashboard.py','feed_scheduling_cp_des_model.py','weekly_schedule_model.py','weekly_schedule_validation.py','weekly_overtime_policy.py','confidence_intervals.py')
    $dataArgs = @()
    foreach ($source in $sources) { $dataArgs += @('--add-data', "$source;.") }
    $dataArgs += @('--add-data', "$(Join-Path $PSScriptRoot 'USER_GUIDE.txt');.")
    $assets = Join-Path $PSScriptRoot 'assets'
    $dataArgs += @('--add-data', "$assets;assets")
    & $python -m PyInstaller --noconfirm --clean --windowed --onedir --name FeedSchedulingPrototype --icon (Join-Path $assets 'feed_scheduling.ico') --collect-all ortools --collect-all simpy --collect-all openpyxl @dataArgs feed_scheduling_dashboard.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }
    Write-Host 'Built dist\FeedSchedulingPrototype. Distribute the complete folder as a ZIP.'
} finally { Pop-Location }
