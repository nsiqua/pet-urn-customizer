param(
    [switch]$BootstrapOnly,
    [string]$WorkRoot = "",
    [string]$SafeInstallRoot = ""
)

$ErrorActionPreference = 'Stop'
$Root = if ($WorkRoot) { $WorkRoot } else { Split-Path -Parent $PSScriptRoot }
Set-Location $Root

Write-Host "=== Pet Urn Customizer Launcher ===" -ForegroundColor Cyan

function Remove-DirLongPath([string]$TargetPath) {
    if (-not $TargetPath -or -not (Test-Path -LiteralPath $TargetPath)) { return }
    $full = [System.IO.Path]::GetFullPath($TargetPath)
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        cmd.exe /d /c "if exist `"\\?\$full`" rmdir /s /q `"\\?\$full`"" 2>$null | Out-Null
    } finally {
        $ErrorActionPreference = $prevEAP
    }
}

function Unblock-TreeSafe([string]$TargetPath) {
    try {
        Get-ChildItem -LiteralPath $TargetPath -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Extension -in '.ps1', '.bat', '.py', '.html', '.json' } |
            Unblock-File -ErrorAction SilentlyContinue
    } catch {}
}

Unblock-TreeSafe $Root

# Clean up any legacy broken in-folder .venv left by earlier versions
$LegacyLocalVenv = Join-Path $Root ".venv"
if (Test-Path -LiteralPath $LegacyLocalVenv) {
    Remove-DirLongPath $LegacyLocalVenv
}

$BaseLocalDir = if ($SafeInstallRoot) { $SafeInstallRoot } else { Join-Path $env:LOCALAPPDATA "PetUrnCustomizer" }
New-Item -ItemType Directory -Path $BaseLocalDir -Force | Out-Null
$SafeAppDir = Join-Path $BaseLocalDir "app"

$normRoot = [System.IO.Path]::GetFullPath($Root).TrimEnd('\')
$normSafeApp = [System.IO.Path]::GetFullPath($SafeAppDir).TrimEnd('\')
$isUnsafeOrigin = ($normRoot.Length -gt 115) -or ($normRoot -like "*\AppData\Local\Packages\*") -or ($normRoot -like "*\AppData\Local\Temp\*")

if (-not $WorkRoot -and $isUnsafeOrigin -and ($normRoot -ine $normSafeApp)) {
    Write-Host "Relocating app out of deep/temporary folder to $SafeAppDir (avoids Windows 260-char path limit)..." -ForegroundColor Yellow
    New-Item -ItemType Directory -Path $SafeAppDir -Force | Out-Null

    $savedValidStripeJson = $null
    $dstStripe = Join-Path $SafeAppDir "stripe_config.json"
    if (Test-Path -LiteralPath $dstStripe) {
        try {
            $dstRaw = Get-Content -LiteralPath $dstStripe -Raw -Encoding UTF8
            $dstCfg = $dstRaw | ConvertFrom-Json
            if ($dstCfg.stripe_api_key -and $dstCfg.stripe_api_key -match '^rk_(live|test)_') {
                $savedValidStripeJson = $dstRaw
            }
        } catch {}
    }

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & robocopy $normRoot $normSafeApp /E /XO /XD .venv venv __pycache__ dist .git /XF *.tmp server_error.log server_startup.log /R:1 /W:1 /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null
        $rc = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    if ($rc -ge 8) {
        throw "Failed to relocate app files to $SafeAppDir (robocopy exit code $rc)."
    }

    if ($savedValidStripeJson -and (Test-Path -LiteralPath $dstStripe)) {
        try {
            $newCfg = (Get-Content -LiteralPath $dstStripe -Raw -Encoding UTF8) | ConvertFrom-Json
            if (-not ($newCfg.stripe_api_key -match '^rk_(live|test)_')) {
                [System.IO.File]::WriteAllText($dstStripe, $savedValidStripeJson, [System.Text.UTF8Encoding]::new($false))
            }
        } catch {}
    }

    Unblock-TreeSafe $SafeAppDir
    if (-not $BootstrapOnly) {
        try {
            $desktop = [Environment]::GetFolderPath("Desktop")
            if ($desktop -and (Test-Path -LiteralPath $desktop)) {
                $wsh = New-Object -ComObject WScript.Shell
                $sc = $wsh.CreateShortcut((Join-Path $desktop "Pet Urn Customizer.lnk"))
                $sc.TargetPath = Join-Path $SafeAppDir "Launch Pet Urn Customizer.bat"
                $sc.WorkingDirectory = $SafeAppDir
                $sc.Description = "Launch Pet Urn Customizer"
                $sc.Save()
            }
        } catch {}
    }
    $Root = $SafeAppDir
    Set-Location $Root
}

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

function Test-VenvHealthy([string]$PyExe) {
    if (-not (Test-Path -LiteralPath $PyExe)) { return $false }
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $PyExe -m pip --version 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $prevEAP
    }
}

$VenvDir = Join-Path $BaseLocalDir "venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$ReqFile = Join-Path $Root "requirements.txt"
$ReqStamp = Join-Path $VenvDir ".req_stamp"

if (-not (Test-VenvHealthy $VenvPython)) {
    Remove-DirLongPath $VenvDir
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
    Write-Host "Creating first-run virtual environment in $VenvDir..." -ForegroundColor Yellow
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $venvArgs = @($SysPy.PrefixArgs) + @('-m', 'venv', $VenvDir)
        & $SysPy.Exe @venvArgs
        $venvCode = $LASTEXITCODE
        if ($venvCode -eq 0 -and (Test-Path -LiteralPath $VenvPython) -and -not (Test-VenvHealthy $VenvPython)) {
            & $VenvPython -m ensurepip --upgrade 2>$null
        }
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    if ($venvCode -ne 0 -or -not (Test-VenvHealthy $VenvPython)) {
        throw "Failed to create healthy virtual environment at $VenvDir (exit code $venvCode)."
    }
}

function Sync-Dependencies {
    # Hash the exact file bytes even when PowerShell cannot autoload Get-FileHash.
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $reqHash = [BitConverter]::ToString($sha.ComputeHash([IO.File]::ReadAllBytes($ReqFile))).Replace('-', '')
    } finally {
        $sha.Dispose()
    }
    $rawStamp = if (Test-Path -LiteralPath $ReqStamp) { Get-Content -LiteralPath $ReqStamp -Raw -ErrorAction SilentlyContinue } else { "" }
    $savedHash = if ($null -ne $rawStamp) { $rawStamp.Trim() } else { "" }
    if ($savedHash -eq $reqHash) { return }

    Write-Host "Installing / updating Python dependencies (first run takes ~2-3 minutes)..." -ForegroundColor Yellow
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($BootstrapOnly) {
            & $VenvPython -m pip --version | Out-Null
            $pipCode = $LASTEXITCODE
        } else {
            & $VenvPython -m pip install --upgrade pip --disable-pip-version-check
            & $VenvPython -m pip install --prefer-binary --disable-pip-version-check -r $ReqFile
            $pipCode = $LASTEXITCODE
        }
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    if ($pipCode -ne 0) {
        throw "Failed to install Python dependencies from requirements.txt (exit code $pipCode)."
    }
    if (-not $BootstrapOnly) {
        Write-Host "Verifying 3D geometry & font engine (first run builds font cache)..." -ForegroundColor DarkGray
        $prevEAP2 = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $checkOut = (& $VenvPython -c "import numpy, trimesh, manifold3d, matplotlib.font_manager, fontTools, PIL; print('Engine OK')" 2>&1) -join "`n"
            $engCode = $LASTEXITCODE
            if ($engCode -ne 0 -and $checkOut -match 'DLL load failed') {
                $winget = Get-Command winget -ErrorAction SilentlyContinue
                if ($winget -and $winget.Source) {
                    Write-Host "Installing Microsoft VC++ Redistributable..." -ForegroundColor Yellow
                    & $winget.Source install --id Microsoft.VCRedist.2015+.x64 -e --source winget --accept-package-agreements --accept-source-agreements
                    $checkOut = (& $VenvPython -c "import numpy, trimesh, manifold3d, matplotlib.font_manager, fontTools, PIL; print('Engine OK')" 2>&1) -join "`n"
                    $engCode = $LASTEXITCODE
                }
            }
        } finally {
            $ErrorActionPreference = $prevEAP2
        }
        if ($engCode -ne 0) {
            throw "3D engine verification failed:`n$checkOut"
        }
    }
    if (-not $BootstrapOnly) { $reqHash | Set-Content -LiteralPath $ReqStamp -Encoding ASCII }
}

if ($BootstrapOnly) {
    Sync-Dependencies
    Write-Host "Bootstrap check succeeded." -ForegroundColor Green
    exit 0
}

function Test-TcpPortFree([int]$CandidatePort) {
    $listener = $null
    try {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $CandidatePort)
        $listener.Start()
        return $true
    } catch {
        return $false
    } finally {
        if ($listener) { $listener.Stop() }
    }
}

$Port = 8000
$AlreadyUp = $false
try {
    $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/api/status" -UseBasicParsing -TimeoutSec 2
    if ($resp.StatusCode -eq 200) {
        $json = $resp.Content | ConvertFrom-Json -ErrorAction SilentlyContinue
        if ($null -ne $json -and $null -ne $json.ready -and $null -ne $json.isMasterHost) { $AlreadyUp = $true }
    }
} catch {}

if (-not $AlreadyUp -and -not (Test-TcpPortFree $Port)) {
    foreach ($candPort in @(8010, 8020, 8030, 8040, 8050)) {
        if (Test-TcpPortFree $candPort) { $Port = $candPort; break }
    }
}
$Url = "http://127.0.0.1:$Port"

Write-Host "Checking GitHub for app and breed updates..." -ForegroundColor DarkGray
$codeUpdatedByLauncher = $false
$prevEAP = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    $updOut = (& $VenvPython (Join-Path $Root "updater.py") 2>$null) -join "`n"
    if ($updOut) {
        try {
            $updObj = $updOut | ConvertFrom-Json -ErrorAction SilentlyContinue
            if ($updObj -and ($updObj.code_updated -eq $true)) { $codeUpdatedByLauncher = $true }
        } catch {}
    }
} finally {
    $ErrorActionPreference = $prevEAP
}
if ($AlreadyUp -and $codeUpdatedByLauncher) {
    Write-Host "Restarting local server to apply newly downloaded update..." -ForegroundColor Yellow
    try {
        $pids = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Where-Object { $_.LocalAddress -in @('127.0.0.1', '::1', '0.0.0.0', '::') } |
            Select-Object -ExpandProperty OwningProcess -Unique
        foreach ($procId in $pids) {
            $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
            $cim = Get-CimInstance Win32_Process -Filter "ProcessId = $procId" -ErrorAction SilentlyContinue
            if ($proc -and $proc.ProcessName -like 'python*' -and $cim -and $cim.CommandLine -like '*server.py*') {
                Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
            }
        }
    } catch {}
    for ($waitIdx = 0; $waitIdx -lt 15; $waitIdx++) {
        if (Test-TcpPortFree $Port) { break }
        Start-Sleep -Milliseconds 200
    }
    $AlreadyUp = $false
}
Sync-Dependencies

$ServerProc = $null
if (-not $AlreadyUp) {
    Write-Host "Starting Pet Urn Customizer backend on $Url..." -ForegroundColor Cyan
    $env:PET_URN_PORT = "$Port"
    $startupLog = Join-Path $Root "server_startup.log"
    $errLog = Join-Path $Root "server_error.log"
    Remove-Item -LiteralPath $startupLog, $errLog -Force -ErrorAction SilentlyContinue
    $ServerProc = Start-Process -FilePath $VenvPython -ArgumentList "`"$(Join-Path $Root 'server.py')`"" -WorkingDirectory $Root -RedirectStandardError $startupLog -WindowStyle Hidden -PassThru

    $serverReady = $false
    $deadline = (Get-Date).AddSeconds(90)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 500
        if ($ServerProc.HasExited) { break }
        try {
            $r = Invoke-WebRequest -Uri "$Url/api/status" -UseBasicParsing -TimeoutSec 2
            if ($r.StatusCode -eq 200) { $serverReady = $true; break }
        } catch {}
    }
    if (-not $serverReady) {
        foreach ($logf in @($errLog, $startupLog)) {
            if (Test-Path -LiteralPath $logf) {
                $txt = Get-Content -LiteralPath $logf -Raw -ErrorAction SilentlyContinue
                if ($txt) { Write-Host $txt -ForegroundColor Red }
            }
        }
        if ($ServerProc -and -not $ServerProc.HasExited) { Stop-Process -Id $ServerProc.Id -Force -ErrorAction SilentlyContinue }
        throw "Backend server failed to respond on $Url within 90 seconds."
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
    $UserProfile = Join-Path $BaseLocalDir "WebProfile"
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
