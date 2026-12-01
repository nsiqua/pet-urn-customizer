$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "=== Pet Urn Customizer Launcher ===" -ForegroundColor Cyan

function Resolve-SystemPython {
    foreach ($cmd in @('python', 'python3')) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found) {
            $ver = & $found.Source -c "import sys; print(sys.version_info >= (3, 10))" 2>$null
            if ($ver -eq "True") { return @($found.Source) }
        }
    }
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        $ver = & $pyLauncher.Source -3 -c "import sys; print(sys.version_info >= (3, 10))" 2>$null
        if ($ver -eq "True") { return @($pyLauncher.Source, "-3") }
    }
    return $null
}

$VenvPython = Join-Path $Root ".venv\Scripts\python.exe"
$ReqFile = Join-Path $Root "requirements.txt"
$ReqStamp = Join-Path $Root ".venv\.req_stamp"

if (-not (Test-Path $VenvPython)) {
    $SysPy = Resolve-SystemPython
    if (-not $SysPy) {
        $winget = Get-Command winget -ErrorAction SilentlyContinue
        if ($winget) {
            Write-Host "Python 3.10+ not found. Attempting automatic install via winget..." -ForegroundColor Yellow
            & $winget.Source install --id Python.Python.3.12 -e --source winget --accept-package-agreements --accept-source-agreements
            $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
            $SysPy = Resolve-SystemPython
        }
    }
    if (-not $SysPy) {
        throw "Python 3.10+ is required. Please install Python 3.12 from python.org (check 'Add Python to PATH') and run again."
    }
    Write-Host "Creating first-run virtual environment (.venv)..." -ForegroundColor Yellow
    if ($SysPy.Count -gt 1) {
        & $SysPy[0] $SysPy[1] -m venv (Join-Path $Root ".venv")
    } else {
        & $SysPy[0] -m venv (Join-Path $Root ".venv")
    }
}

$NeedDeps = -not (Test-Path $ReqStamp)
if (-not $NeedDeps -and (Test-Path $ReqFile)) {
    if ((Get-Item $ReqFile).LastWriteTimeUtc -gt (Get-Item $ReqStamp).LastWriteTimeUtc) {
        $NeedDeps = $true
    }
}
if ($NeedDeps) {
    Write-Host "Installing / updating Python dependencies..." -ForegroundColor Yellow
    & $VenvPython -m pip install --upgrade pip --quiet
    & $VenvPython -m pip install -r $ReqFile
    New-Item -ItemType File -Path $ReqStamp -Force | Out-Null
}

$Url = "http://127.0.0.1:8000"
$AlreadyUp = $false
try {
    $resp = Invoke-WebRequest -Uri "$Url/api/status" -UseBasicParsing -TimeoutSec 2
    if ($resp.StatusCode -eq 200) {
        $json = $resp.Content | ConvertFrom-Json -ErrorAction SilentlyContinue
        if ($null -ne $json -and $null -ne $json.ready) { $AlreadyUp = $true }
    }
} catch {}

if (-not $AlreadyUp) {
    Write-Host "Checking GitHub for app and breed updates..." -ForegroundColor DarkGray
    & $VenvPython (Join-Path $Root "updater.py")
}

$ServerProc = $null
if (-not $AlreadyUp) {
    Write-Host "Starting Pet Urn Customizer backend..." -ForegroundColor Cyan
    $ServerProc = Start-Process -FilePath $VenvPython -ArgumentList "`"$(Join-Path $Root 'server.py')`"" -WorkingDirectory $Root -WindowStyle Hidden -PassThru
    $deadline = (Get-Date).AddSeconds(35)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 400
        try {
            $r = Invoke-WebRequest -Uri "$Url/api/status" -UseBasicParsing -TimeoutSec 2
            if ($r.StatusCode -eq 200) { break }
        } catch {}
        if ($ServerProc.HasExited) {
            throw "Server exited unexpectedly. Check server_error.log for details."
        }
    }
}

$BrowserExe = $null
foreach ($candidate in @(
    "$env:ProgramFiles(x86)\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
)) {
    if (Test-Path $candidate) { $BrowserExe = $candidate; break }
}

if ($BrowserExe) {
    Write-Host "Opening Pet Urn Customizer window..." -ForegroundColor Green
    $UserProfile = Join-Path $env:LocalAppData "PetUrnCustomizer\WebProfile"
    $AppProc = Start-Process -FilePath $BrowserExe -ArgumentList "--app=$Url", "--user-data-dir=`"$UserProfile`"", "--window-size=1320,860" -PassThru
    $AppProc.WaitForExit()
} else {
    Start-Process $Url
    Write-Host "Opened in default browser. Press Enter here when finished to stop the server." -ForegroundColor Yellow
    [void][System.Console]::ReadLine()
}

if ($ServerProc -and -not $ServerProc.HasExited) {
    Stop-Process -Id $ServerProc.Id -Force -ErrorAction SilentlyContinue
}
