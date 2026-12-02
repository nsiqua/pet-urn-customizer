param(
    [switch]$BootstrapOnly,
    [string]$WorkRoot = ""
)

$ErrorActionPreference = 'Stop'
$Root = if ($WorkRoot) { $WorkRoot } else { Split-Path -Parent $PSScriptRoot }
Set-Location $Root

Write-Host "=== Pet Urn Customizer Launcher ===" -ForegroundColor Cyan

function Resolve-SystemPython {
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        foreach ($cmd in @('python', 'python3')) {
            foreach ($cand in @(Get-Command $cmd -CommandType Application -All -ErrorAction SilentlyContinue)) {
                if (-not $cand.Source -or $cand.Source -like "*\Microsoft\WindowsApps\*") { continue }
                try {
                    $ver = (& $cand.Source -c "import sys; print(sys.version_info >= (3, 10))" 2>$null) -join ''
                    if ($LASTEXITCODE -eq 0 -and $ver.Trim() -eq 'True') {
                        return [PSCustomObject]@{ Exe = $cand.Source; PrefixArgs = @() }
                    }
                } catch {}
            }
        }
        $pyLauncher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue
        if ($pyLauncher -and $pyLauncher.Source) {
            try {
                $ver = (& $pyLauncher.Source -3 -c "import sys; print(sys.version_info >= (3, 10))" 2>$null) -join ''
                if ($LASTEXITCODE -eq 0 -and $ver.Trim() -eq 'True') {
                    return [PSCustomObject]@{ Exe = $pyLauncher.Source; PrefixArgs = @('-3') }
                }
            } catch {}
        }
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    return $null
}

$VenvDir = Join-Path $Root ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$ReqFile = Join-Path $Root "requirements.txt"
$ReqStamp = Join-Path $VenvDir ".req_stamp"

function Sync-Dependencies {
    $needDeps = -not (Test-Path $ReqStamp)
    if (-not $needDeps -and (Test-Path $ReqFile)) {
        if ((Get-Item $ReqFile).LastWriteTimeUtc -gt (Get-Item $ReqStamp).LastWriteTimeUtc) {
            $needDeps = $true
        }
    }
    if (-not $needDeps) { return }
    Write-Host "Installing / updating Python dependencies..." -ForegroundColor Yellow
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($BootstrapOnly) {
            & $VenvPython --version | Out-Null
            $pipCode = $LASTEXITCODE
        } else {
            & $VenvPython -m pip install --upgrade pip --quiet
            & $VenvPython -m pip install -r $ReqFile
            $pipCode = $LASTEXITCODE
        }
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    if ($pipCode -ne 0) {
        throw "Failed to install Python dependencies from requirements.txt (exit code $pipCode)."
    }
    New-Item -ItemType File -Path $ReqStamp -Force | Out-Null
}

if (-not (Test-Path $VenvPython)) {
    $SysPy = Resolve-SystemPython
    if (-not $SysPy) {
        $winget = Get-Command winget -ErrorAction SilentlyContinue
        if ($winget -and $winget.Source) {
            Write-Host "Python 3.10+ not found. Attempting automatic install via winget..." -ForegroundColor Yellow
            $prevEAP = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                & $winget.Source install --id Python.Python.3.12 -e --source winget --accept-package-agreements --accept-source-agreements
            } finally {
                $ErrorActionPreference = $prevEAP
            }
            $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
            $SysPy = Resolve-SystemPython
        }
    }
    if (-not $SysPy) {
        throw "Python 3.10+ is required. Please install Python 3.12 from python.org (check 'Add Python to PATH') and run again."
    }
    Write-Host "Creating first-run virtual environment (.venv)..." -ForegroundColor Yellow
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $venvArgs = @($SysPy.PrefixArgs) + @('-m', 'venv', $VenvDir)
        & $SysPy.Exe @venvArgs
        $venvCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    if ($venvCode -ne 0 -or -not (Test-Path $VenvPython)) {
        throw "Failed to create virtual environment at $VenvDir (exit code $venvCode)."
    }
}

if ($BootstrapOnly) {
    Sync-Dependencies
    Write-Host "Bootstrap check succeeded." -ForegroundColor Green
    exit 0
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
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $VenvPython (Join-Path $Root "updater.py")
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    Sync-Dependencies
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
    $launchStart = Get-Date
    $AppProc = Start-Process -FilePath $BrowserExe -ArgumentList "--app=$Url", "--user-data-dir=`"$UserProfile`"", "--window-size=1320,860", "--no-first-run", "--no-default-browser-check" -PassThru
    $AppProc.WaitForExit()
    $elapsedSec = ((Get-Date) - $launchStart).TotalSeconds
    if ($elapsedSec -lt 4.0 -and $ServerProc -and -not $ServerProc.HasExited) {
        Write-Host "Pet Urn Customizer is open! Keep this console open while using the app, and press Enter when finished to stop the background server." -ForegroundColor Yellow
        [void][System.Console]::ReadLine()
    }
} else {
    Start-Process $Url
    if ($ServerProc -and -not $ServerProc.HasExited) {
        Write-Host "Opened in default browser. Press Enter here when finished to stop the server." -ForegroundColor Yellow
        [void][System.Console]::ReadLine()
    }
}

if ($ServerProc -and -not $ServerProc.HasExited) {
    Stop-Process -Id $ServerProc.Id -Force -ErrorAction SilentlyContinue
}
