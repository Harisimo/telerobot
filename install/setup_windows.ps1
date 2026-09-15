# TeLeRobot Windows + WSL setup bootstrap
# Run from the project root with:
#   powershell -ExecutionPolicy Bypass -File install\setup_windows.ps1

$ErrorActionPreference = "Stop"
$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$ProjectRootWin = $ProjectRoot.Path
$ProjectRootWsl = $null
$RuntimeDir = Join-Path $ProjectRootWin "_runtime"
$InstallStatePath = Join-Path $RuntimeDir "install_state.json"
$script:SetupErrorLog = Join-Path $RuntimeDir "setup_last_error.log"

New-Item -ItemType Directory -Path $RuntimeDir -Force | Out-Null

if (Test-Path -LiteralPath $InstallStatePath) {
    $script:InstallState = Get-Content -LiteralPath $InstallStatePath -Raw | ConvertFrom-Json
    if ($script:InstallState.PSObject.Properties.Name -contains "platform") {
        if ($script:InstallState.platform -ne "windows_wsl") {
            throw "The existing installation receipt belongs to another platform."
        }
    } else {
        $script:InstallState | Add-Member -NotePropertyName platform -NotePropertyValue "windows_wsl"
    }
} else {
    $script:InstallState = [pscustomobject][ordered]@{
        schema_version = 1
        platform = "windows_wsl"
        windows_python_installed = $false
        usbipd_installed = $false
        ubuntu_installed = $false
        selected_wsl_distro = $null
        previous_default_wsl_distro = $null
        default_wsl_changed = $false
        wslconfig_captured = $false
        wslconfig_existed = $false
        wslconfig_content_base64 = ""
        wslconfig_changed = $false
        firewall_rules_created = @()
        wsl_packages_installed = @()
        certificate_trust_created = $false
        trusted_certificate_thumbprint = $null
    }
}

foreach ($property in @{
    certificate_trust_created = $false
    trusted_certificate_thumbprint = $null
}.GetEnumerator()) {
    if (-not ($script:InstallState.PSObject.Properties.Name -contains $property.Key)) {
        $script:InstallState | Add-Member -NotePropertyName $property.Key -NotePropertyValue $property.Value
    }
}

function Save-InstallState {
    $temporary = "$InstallStatePath.new"
    $script:InstallState | ConvertTo-Json -Depth 5 |
        Set-Content -LiteralPath $temporary -Encoding UTF8
    Move-Item -LiteralPath $temporary -Destination $InstallStatePath -Force
}

function Add-OwnedListItem([string]$Property, [string]$Value) {
    $items = @($script:InstallState.$Property)
    if ($Value -notin $items) {
        $script:InstallState.$Property = @($items + $Value)
        Save-InstallState
    }
}

function Remove-OwnedTrustedCertificate([string]$Thumbprint) {
    if ([string]::IsNullOrWhiteSpace($Thumbprint)) { return }

    $normalized = $Thumbprint.Replace(" ", "").ToUpperInvariant()
    $store = [System.Security.Cryptography.X509Certificates.X509Store]::new(
        "Root",
        [System.Security.Cryptography.X509Certificates.StoreLocation]::CurrentUser
    )
    try {
        $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadWrite)
        foreach ($certificate in @($store.Certificates | Where-Object { $_.Thumbprint -eq $normalized })) {
            $store.Remove($certificate)
        }
    } finally {
        $store.Close()
    }
}

function Install-TrustedCertificate([string]$CertificatePath) {
    if (-not (Test-Path -LiteralPath $CertificatePath -PathType Leaf)) {
        throw "Generated HTTPS certificate was not found: $CertificatePath"
    }

    $certificate = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($CertificatePath)
    try {
        if ($certificate.Subject -ne "CN=localhost" -or $certificate.Issuer -ne $certificate.Subject) {
            throw "Refusing to trust an unexpected HTTPS certificate. Rerun setup to regenerate it."
        }

        $thumbprint = $certificate.Thumbprint.Replace(" ", "").ToUpperInvariant()
        $previousThumbprint = [string]$script:InstallState.trusted_certificate_thumbprint
        $previousOwned = [bool]$script:InstallState.certificate_trust_created

        if ($previousOwned -and $previousThumbprint -and $previousThumbprint -ne $thumbprint) {
            Remove-OwnedTrustedCertificate $previousThumbprint
        }

        $store = [System.Security.Cryptography.X509Certificates.X509Store]::new(
            "Root",
            [System.Security.Cryptography.X509Certificates.StoreLocation]::CurrentUser
        )
        try {
            $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadWrite)
            $alreadyTrusted = @($store.Certificates | Where-Object { $_.Thumbprint -eq $thumbprint }).Count -gt 0
            if (-not $alreadyTrusted) {
                $store.Add($certificate)
                $script:InstallState.certificate_trust_created = $true
                Write-Ok "Trusted the TeLeRobot HTTPS certificate for this Windows user"
            } elseif ($previousOwned -and $previousThumbprint -eq $thumbprint) {
                $script:InstallState.certificate_trust_created = $true
                Write-Ok "TeLeRobot HTTPS certificate is already trusted"
            } else {
                $script:InstallState.certificate_trust_created = $false
                Write-Ok "HTTPS certificate was already trusted outside TeLeRobot setup"
            }
        } finally {
            $store.Close()
        }

        $script:InstallState.trusted_certificate_thumbprint = $thumbprint
        Save-InstallState
    } finally {
        $certificate.Dispose()
    }
}

Save-InstallState

trap {
    $errorDir = Split-Path -Parent $script:SetupErrorLog
    New-Item -ItemType Directory -Path $errorDir -Force -ErrorAction SilentlyContinue | Out-Null
    $summary = "{0}: {1}" -f $_.Exception.GetType().Name, $_.Exception.Message
    Set-Content -LiteralPath $script:SetupErrorLog -Value $summary -Encoding UTF8 -ErrorAction SilentlyContinue
    Write-Host ""
    Write-Host "TeLeRobot setup could not finish." -ForegroundColor Red
    Write-Host $_.Exception.Message -ForegroundColor Yellow
    Write-Host "A short diagnostic was saved to _runtime\setup_last_error.log." -ForegroundColor Yellow
    Write-Host "Fix the item above, then rerun Setup_TeLeRobot.bat; setup is safe to rerun." -ForegroundColor Yellow
    exit 1
}

function Write-Step($Message) {
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Ok($Message) {
    Write-Host "[OK] $Message" -ForegroundColor Green
}

function Write-Skip($Message) {
    Write-Host "[SKIP] $Message" -ForegroundColor Yellow
}

function Write-Warn($Message) {
    Write-Host "[WARN] $Message" -ForegroundColor Yellow
}

function Require-Command($Command, $InstallHint) {
    if (-not (Get-Command $Command -ErrorAction SilentlyContinue)) {
        Write-Host "[MISSING] $Command" -ForegroundColor Red
        Write-Host $InstallHint -ForegroundColor Yellow
        throw "Required command missing: $Command"
    }

    Write-Ok "$Command found"
}

function Convert-ToWslPath($WindowsPath) {
    $full = [System.IO.Path]::GetFullPath($WindowsPath)
    $drive = $full.Substring(0, 1).ToLower()
    $rest = $full.Substring(2).Replace([char]92, '/')
    return "/mnt/$drive$rest"
}

function Refresh-Path {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machinePath;$userPath"
}

function Get-DefaultWslDistro {
    $lxss = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss"
    try {
        $defaultId = (Get-ItemProperty -LiteralPath $lxss -ErrorAction Stop).DefaultDistribution
        if (-not $defaultId) { return $null }
        return (Get-ItemProperty -LiteralPath (Join-Path $lxss $defaultId) -ErrorAction Stop).DistributionName
    } catch {
        return $null
    }
}

function Test-WingetPackageInstalled([string]$Id) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { return $false }
    $output = winget list --id $Id --exact --accept-source-agreements 2>$null | Out-String
    return $LASTEXITCODE -eq 0 -and $output -match [regex]::Escape($Id)
}


function Ensure-WslCommandAvailable {
    Write-Step "Checking WSL availability"

    if (Get-Command wsl -ErrorAction SilentlyContinue) {
        Write-Ok "wsl found"
        return
    }

    Write-Host "[MISSING] wsl" -ForegroundColor Red
    Write-Host ""
    Write-Warn "Windows Subsystem for Linux is not installed or not available in PATH."
    Write-Host "Please install WSL manually, then rerun this setup:" -ForegroundColor Yellow
    Write-Host ""
    Write-Host "  Open PowerShell as Administrator and run:" -ForegroundColor Green
    Write-Host "    wsl --install" -ForegroundColor Green
    Write-Host ""
    Write-Host "After installation/reboot, rerun Setup_TeLeRobot.bat." -ForegroundColor Yellow
    throw "WSL is missing. Please install WSL manually and rerun setup."
}

function Test-PythonCommand {
    param([string]$Command)

    try {
        $result = cmd /c "$Command --version" 2>&1
        $text = ($result | Out-String)

        if ($LASTEXITCODE -eq 0 -and $text -match "Python\s+3\.12(?:\.|\s|$)") {
            return $true
        }

        return $false
    } catch {
        return $false
    }
}

function Test-WindowsPythonExecutable {
    param([string]$ExecutablePath)

    if (-not (Test-Path -LiteralPath $ExecutablePath -PathType Leaf)) {
        return $false
    }

    try {
        & $ExecutablePath -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3,12) else 1)" *> $null
        return $LASTEXITCODE -eq 0
    } catch {
        return $false
    }
}

function Test-WindowsVenvUsable {
    param([string]$VenvPath)

    $venvPython = Join-Path $VenvPath "Scripts\python.exe"
    $venvPythonw = Join-Path $VenvPath "Scripts\pythonw.exe"
    return (Test-WindowsPythonExecutable $venvPython) -and
        (Test-WindowsPythonExecutable $venvPythonw)
}

function Remove-StaleWindowsVenv {
    param(
        [string]$VenvPath,
        [string]$RuntimePath
    )

    $resolvedRuntime = (Resolve-Path -LiteralPath $RuntimePath -ErrorAction Stop).Path
    $resolvedVenv = (Resolve-Path -LiteralPath $VenvPath -ErrorAction Stop).Path
    $expectedVenv = [System.IO.Path]::GetFullPath((Join-Path $resolvedRuntime "windows-venv"))
    $actualVenv = [System.IO.Path]::GetFullPath($resolvedVenv)

    if (-not ([StringComparer]::OrdinalIgnoreCase.Equals($actualVenv, $expectedVenv))) {
        throw "Refusing to remove an unexpected Windows venv path: $actualVenv"
    }

    Write-Warn "Removing only the unusable Windows venv: $actualVenv"
    Remove-Item -LiteralPath $actualVenv -Recurse -Force
}

function Get-WorkingWindowsPythonCommand {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        if (Test-PythonCommand "py -3.12") {
            return "py -3.12"
        }
    }

    if (Get-Command python -ErrorAction SilentlyContinue) {
        if (Test-PythonCommand "python") {
            return "python"
        }
    }

    return $null
}

function Ensure-WindowsPython {
    Write-Step "Checking Windows Python"

    $workingPython = Get-WorkingWindowsPythonCommand

    if ($workingPython) {
        Write-Ok "Windows Python found: $workingPython"
        $script:PythonCmd = $workingPython
        return
    }

    Write-Warn "A working Windows Python was not found."
    Write-Host "Attempting to install Python 3.12 using winget..." -ForegroundColor Cyan

    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Host "[MISSING] winget" -ForegroundColor Red
        Write-Host "Install Python 3.12 manually from https://www.python.org/downloads/windows/ and rerun setup." -ForegroundColor Yellow
        throw "Windows Python missing and winget unavailable."
    }

    $pythonAlreadyInstalled = Test-WingetPackageInstalled "Python.Python.3.12"
    winget install -e --id Python.Python.3.12

    if ($LASTEXITCODE -ne 0) {
        throw "Python 3.12 installation failed. Install Python manually and rerun setup."
    }

    if (-not $pythonAlreadyInstalled) {
        $script:InstallState.windows_python_installed = $true
        Save-InstallState
    }

    Write-Host "Refreshing PowerShell PATH..." -ForegroundColor Cyan
    Refresh-Path

    $workingPython = Get-WorkingWindowsPythonCommand

    if ($workingPython) {
        Write-Ok "Windows Python found after install: $workingPython"
        $script:PythonCmd = $workingPython
        return
    }

    Write-Warn "Python was installed, but this PowerShell session cannot see it yet."
    throw "Close this PowerShell window, reopen it, and rerun Setup_TeLeRobot.bat."
}

function Get-WslDistros {
    if (-not (Get-Command wsl -ErrorAction SilentlyContinue)) {
        return @()
    }

    return @(
        wsl --list --quiet 2>$null |
        ForEach-Object { ($_ -replace "`0", "").Trim() } |
        Where-Object { $_ }
    )
}

function Get-TelerobotWslDistro {
    $distros = Get-WslDistros

    foreach ($candidate in @("Ubuntu-24.04", "Ubuntu-22.04", "Ubuntu")) {
        if ($distros -contains $candidate) {
            $rawVersion = ""

            try {
                # Avoid nested bash/python quoting. Call python3 directly.
                $rawVersion = (wsl -d $candidate -- python3 --version 2>$null)
            } catch {
                Write-Warn "Could not query Python version for WSL distro '$candidate'."
                continue
            }

            $version = "unknown"

            if ($rawVersion -match "Python\s+(\d+\.\d+)") {
                $version = $Matches[1]
            }

            if ($version -eq "3.12") {
                return $candidate
            }

            Write-Warn "Found WSL distro '$candidate' but it uses Python $version. TeLeRobot release lock expects Python 3.12."
        }
    }

    return $null
}

function Install-UbuntuIfMissing {
    $ubuntu = Get-TelerobotWslDistro

    if ($ubuntu) {
        Write-Ok "Compatible Ubuntu WSL distro found: $ubuntu"
        return $ubuntu
    }

    Write-Warn "No compatible Ubuntu WSL distro found."
    Write-Host "TeLeRobot needs Ubuntu 24.04 with Python 3.12 for the pinned dependency lock." -ForegroundColor Yellow
    Write-Host ""
    Write-Host "Attempting to install Ubuntu 24.04 using: wsl --install -d Ubuntu-24.04" -ForegroundColor Cyan
    Write-Host ""
    Write-Warn "If Ubuntu opens and asks for a Unix username/password, create them."
    Write-Warn "When you reach the Ubuntu prompt, type: exit"
    Write-Host ""

    $ubuntuWasRegistered = "Ubuntu-24.04" -in (Get-WslDistros)
    wsl --install -d Ubuntu-24.04 | Out-Host

    if ($LASTEXITCODE -ne 0) {
        throw "Ubuntu 24.04 installation failed. Install manually with: wsl --install -d Ubuntu-24.04"
    }

    if (-not $ubuntuWasRegistered) {
        $script:InstallState.ubuntu_installed = $true
        Save-InstallState
    }

    Start-Sleep -Seconds 2

    $ubuntu = Get-TelerobotWslDistro

    if (-not $ubuntu) {
        throw "Ubuntu 24.04 was installed but is not ready. Open Ubuntu 24.04 once, create the Linux username/password, type exit, then rerun setup."
    }

    wsl -d $ubuntu -- bash -lc "echo ubuntu-ready" | Out-Host

    if ($LASTEXITCODE -ne 0) {
        throw "Ubuntu exists but is not initialized. Open it once, create username/password, type exit, then rerun setup."
    }

    Write-Ok "Ubuntu WSL distro is ready: $ubuntu"
    return $ubuntu
}


function Ensure-WslMirroredNetworking {
    Write-Step "Ensuring WSL mirrored networking"

    $wslConfig = Join-Path $env:USERPROFILE ".wslconfig"
    $needsWrite = $true

    if (-not $script:InstallState.wslconfig_captured) {
        $script:InstallState.wslconfig_existed = Test-Path -LiteralPath $wslConfig
        if ($script:InstallState.wslconfig_existed) {
            $bytes = [System.IO.File]::ReadAllBytes($wslConfig)
            $script:InstallState.wslconfig_content_base64 = [Convert]::ToBase64String($bytes)
        }
        $script:InstallState.wslconfig_captured = $true
        Save-InstallState
    }

    if (Test-Path $wslConfig) {
        $existing = Get-Content $wslConfig -Raw -ErrorAction SilentlyContinue
        if ($existing -match "networkingMode\s*=\s*mirrored") {
            Write-Ok "WSL mirrored networking already enabled"
            $needsWrite = $false
        }
    }

    if ($needsWrite) {
        $existing = ""
        if (Test-Path $wslConfig) {
            $existing = Get-Content $wslConfig -Raw -ErrorAction SilentlyContinue
        }

        if ($existing -match "\[wsl2\]") {
            if ($existing -match "networkingMode\s*=") {
                $existing = $existing -replace "networkingMode\s*=.*", "networkingMode=mirrored"
            } else {
                $existing = $existing -replace "\[wsl2\]", "[wsl2]`r`nnetworkingMode=mirrored"
            }
            Set-Content -Path $wslConfig -Value $existing -Encoding ASCII
        } else {
            $wsl2Block = @"
[wsl2]
networkingMode=mirrored
"@
            $updated = if ([string]::IsNullOrWhiteSpace($existing)) {
                $wsl2Block
            } else {
                $existing.TrimEnd() + "`r`n`r`n" + $wsl2Block
            }
            Set-Content -Path $wslConfig -Value $updated -Encoding ASCII
        }

        Write-Ok "Enabled WSL mirrored networking in $wslConfig"
        $script:InstallState.wslconfig_changed = $true
        Save-InstallState
        Write-Warn "Restarting WSL to apply mirrored networking..."
        wsl --shutdown
    }
}

function Ensure-FirewallPort {
    param(
        [int]$Port = 8765,
        [string]$RuleName = "TeLeRobot 8765"
    )

    Write-Step "Ensuring Windows firewall allows TeLeRobot port $Port"

    $rule = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue

    if ($rule) {
        Write-Ok "Firewall rule already exists: $RuleName"
        return
    }

    try {
        New-NetFirewallRule -DisplayName $RuleName -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow | Out-Null
        Add-OwnedListItem "firewall_rules_created" $RuleName
        Write-Ok "Firewall rule added: $RuleName"
    } catch {
        Write-Warn "Could not add firewall rule without elevation. Requesting administrator permission..."

        $cmd = "New-NetFirewallRule -DisplayName '$RuleName' -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow"
        Start-Process PowerShell -Verb RunAs -Wait -ArgumentList "-NoProfile -ExecutionPolicy Bypass -Command `"$cmd`""

        $rule = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
        if ($rule) {
            Add-OwnedListItem "firewall_rules_created" $RuleName
            Write-Ok "Firewall rule added after elevation: $RuleName"
        } else {
            throw "Failed to create firewall rule for port $Port. Add it manually or run setup as Administrator."
        }
    }
}

function Invoke-WslScript($ScriptText) {
    if (-not $script:WslDistro) {
        throw "No WSL distro selected."
    }

    $tempFile = Join-Path $env:TEMP ("telerobot_setup_" + [System.Guid]::NewGuid().ToString() + ".sh")

    try {
        # Force LF line endings. Bash does not like PowerShell CRLF here-strings.
        $cleanScript = $ScriptText -replace "`r`n", "`n"
        $cleanScript = $cleanScript -replace "`r", "`n"

        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($tempFile, $cleanScript, $utf8NoBom)

        $tempFileWsl = Convert-ToWslPath $tempFile

        wsl -d $script:WslDistro -- bash $tempFileWsl

        if ($LASTEXITCODE -ne 0) {
            throw "WSL script failed."
        }
    }
    finally {
        if (Test-Path $tempFile) {
            Remove-Item -Force $tempFile
        }
    }
}

function Record-MissingWslPackages([string[]]$Packages) {
    $missing = @()

    foreach ($package in $Packages) {
        # Avoid dpkg-query's ${Status} format placeholder crossing PowerShell
        # and WSL argument parsing. The status form is still exact: a package
        # with only residual configuration files must be treated as missing.
        $previousErrorPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = "SilentlyContinue"
            $packageStatus = @(
                wsl -d $script:WslDistro -- dpkg-query -s $package 2>$null
            )
            $queryExitCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousErrorPreference
        }
        $installed = $queryExitCode -eq 0 -and (
            $packageStatus -contains "Status: install ok installed"
        )
        if (-not $installed) {
            $missing += $package
            Add-OwnedListItem "wsl_packages_installed" $package
        }
    }

    return $missing
}

$ProjectRootWsl = Convert-ToWslPath $ProjectRootWin

Write-Host "TeLeRobot Windows + WSL setup" -ForegroundColor Cyan
Write-Host "Project root: $ProjectRootWin"
Write-Host "WSL path:     $ProjectRootWsl"

Write-Step "Checking Windows prerequisites"

Ensure-WslCommandAvailable

if (-not (Get-Command usbipd -ErrorAction SilentlyContinue)) {
    Write-Warn "usbipd-win is missing."
    Write-Host "usbipd-win is required for attaching the robot arm to WSL. Cameras remain Windows-native." -ForegroundColor Yellow

    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "Attempting to install usbipd-win using winget..." -ForegroundColor Cyan
        Write-Host "A Windows installer window or UAC prompt may appear." -ForegroundColor Yellow

        $usbipdAlreadyInstalled = Test-WingetPackageInstalled "dorssel.usbipd-win"
        winget install --interactive --exact dorssel.usbipd-win

        if ($LASTEXITCODE -ne 0) {
            throw "usbipd-win installation failed. Install it manually from https://github.com/dorssel/usbipd-win/releases and rerun setup."
        }

        if (-not $usbipdAlreadyInstalled) {
            $script:InstallState.usbipd_installed = $true
            Save-InstallState
        }

        Write-Host ""
        Write-Warn "usbipd-win was installed or updated."
        Write-Host "Refreshing PowerShell PATH..." -ForegroundColor Cyan
        Refresh-Path
    } else {
        throw "usbipd-win is missing and winget was not found. Install usbipd-win manually and rerun setup."
    }
}

if (-not (Get-Command usbipd -ErrorAction SilentlyContinue)) {
    throw "usbipd was installed but is not available in this PowerShell session. Open a new PowerShell window and rerun setup_windows.ps1."
}

Write-Ok "usbipd found"

Ensure-WindowsPython

Write-Step "Checking/registering Ubuntu WSL distro"

$script:WslDistro = Install-UbuntuIfMissing
$script:InstallState.selected_wsl_distro = $script:WslDistro
Write-Ok "Using WSL distro: $script:WslDistro"

Write-Host "Setting Ubuntu as default WSL distro for launcher compatibility..." -ForegroundColor Cyan
$previousDefault = Get-DefaultWslDistro
if (-not $script:InstallState.previous_default_wsl_distro) {
    $script:InstallState.previous_default_wsl_distro = $previousDefault
}

if ($previousDefault -and $previousDefault -ne $script:WslDistro) {
    $script:InstallState.default_wsl_changed = $true
}
Save-InstallState
wsl --set-default $script:WslDistro

if ($LASTEXITCODE -ne 0) {
    throw "Failed to set Ubuntu as default WSL distro."
}

Write-Ok "Default WSL distro set to: $script:WslDistro"

Ensure-WslMirroredNetworking
Ensure-FirewallPort -Port 8765 -RuleName "TeLeRobot 8765"
Ensure-FirewallPort -Port 8080 -RuleName "TeLeRobot 8080"
Ensure-FirewallPort -Port 8770 -RuleName "TeLeRobot Dashboard 8770"

Write-Step "Creating the dedicated Windows launcher environment"

$PythonCmd = $script:PythonCmd
$WinReq = Join-Path $ProjectRootWin "install\requirements-windows.txt"
$WinVenv = Join-Path $RuntimeDir "windows-venv"
$WinPython = Join-Path $WinVenv "Scripts\python.exe"

if (Test-Path -LiteralPath $WinVenv) {
    if (Test-WindowsVenvUsable $WinVenv) {
        Write-Ok "Dedicated Windows launcher environment is usable"
    } else {
        Write-Warn "The existing dedicated Windows launcher environment is stale or unusable."
        Remove-StaleWindowsVenv -VenvPath $WinVenv -RuntimePath $RuntimeDir
    }
}

if (-not (Test-WindowsVenvUsable $WinVenv)) {
    Write-Host "Creating the dedicated Windows launcher environment with $PythonCmd..." -ForegroundColor Cyan
    cmd /c "$PythonCmd -m venv `"$WinVenv`""
    if ($LASTEXITCODE -ne 0) {
        throw "Could not create the dedicated Windows launcher environment."
    }
}

if (-not (Test-WindowsVenvUsable $WinVenv)) {
    throw "The dedicated Windows launcher environment was created but cannot run Python 3.12."
}

& $WinPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw "Could not prepare pip in the dedicated Windows launcher environment."
}

if (Test-Path $WinReq) {
    & $WinPython -m pip install -r $WinReq
} else {
    & $WinPython -m pip install pyyaml
}

if ($LASTEXITCODE -ne 0) {
    throw "Windows launcher dependency install failed."
}

Write-Step "Checking Windows Camera Bridge dependency"

& $WinPython -c "import cv2"

if ($LASTEXITCODE -eq 0) {
    Write-Ok "opencv-python is available for Windows Camera Bridge"
} else {
    Write-Warn "opencv-python is missing. Installing Windows Camera Bridge dependency..."
    & $WinPython -m pip install opencv-python

    if ($LASTEXITCODE -ne 0) {
        throw "Failed to install opencv-python. Windows Camera Bridge will not work without it."
    }

    Write-Ok "Installed opencv-python for Windows Camera Bridge"
}

Write-Step "Preparing Ubuntu WSL system packages"

$missingWslPackages = @(Record-MissingWslPackages @(
    "python3", "python3-venv", "python3-pip", "v4l-utils",
    "openssl", "ffmpeg", "libgl1", "libglib2.0-0t64"
))

if ($missingWslPackages.Count -gt 0) {
    Write-Host "Missing WSL packages: $($missingWslPackages -join ', ')" -ForegroundColor Yellow
    Write-Host "You may be asked for your Ubuntu sudo password."
    $missingPackageList = $missingWslPackages -join ' '
    Invoke-WslScript @"
set -e
sudo apt-get update
sudo apt-get install -y $missingPackageList
"@
} else {
    Write-Skip "All declared WSL system packages are already installed"
}

Write-Step "Creating/updating WSL virtual environment from locked dependencies"

$SetupScriptTemplate = @'
set -e

python3 -m venv ~/telerobot-venv-0.6
source ~/telerobot-venv-0.6/bin/activate

python3 -m pip install --upgrade pip wheel 'setuptools>=71,<81'

cd '__PROJECT_ROOT_WSL__'

LOCK_FILE='install/requirements-wsl-lock.txt'
if [ ! -f "$LOCK_FILE" ]; then
  echo 'ERROR: The reviewed WSL requirements lock file was not found.'
  echo 'Expected install/requirements-wsl-lock.txt.'
  exit 1
fi
tr -d '\r' < "$LOCK_FILE" | grep -Fxq 'lerobot==0.6.1' || {
  echo 'ERROR: The reviewed WSL requirements lock does not target LeRobot 0.6.1.'
  exit 1
}

echo "Installing exact pinned WSL dependency versions from $LOCK_FILE..."
python3 -m pip install --no-deps -r "$LOCK_FILE"

echo 'Installing TeLeRobot project in editable mode without dependency resolution...'
python3 -m pip install -e '__PROJECT_ROOT_WSL__' --no-deps

echo 'Verifying TeLeRobot package install...'
python3 -m pip show telerobot
python3 -c 'import telerobot; print(telerobot.__file__)'

echo 'Checking installed dependencies...'
python3 -m pip check
'@

$SetupScript = $SetupScriptTemplate.Replace("__PROJECT_ROOT_WSL__", $ProjectRootWsl)
Invoke-WslScript $SetupScript

Write-Step "Generating SSL certificate if needed"

$LanIp = "127.0.0.1"
$LanProbe = [System.Net.Sockets.UdpClient]::new()
try {
    $LanProbe.Connect("10.255.255.255", 1)
    $LanIp = ([System.Net.IPEndPoint]$LanProbe.Client.LocalEndPoint).Address.ToString()
} catch {
    Write-Warning "Could not detect the LAN IP; certificate will cover localhost only."
} finally {
    $LanProbe.Dispose()
}

$SslScript = @"
set -e
cd '$ProjectRootWsl'
mkdir -p ssl_cert

if [ ! -f ssl_cert/server.key ] || [ ! -f ssl_cert/server.crt ] || ! openssl x509 -in ssl_cert/server.crt -noout -checkip '$LanIp' >/dev/null 2>&1 || ! openssl verify -CAfile ssl_cert/server.crt ssl_cert/server.crt >/dev/null 2>&1; then
  openssl req -x509 -newkey rsa:4096 -keyout ssl_cert/server.key.new -out ssl_cert/server.crt.new -days 365 -nodes -subj '/CN=localhost' -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1,IP:$LanIp'
  mv ssl_cert/server.key.new ssl_cert/server.key
  mv ssl_cert/server.crt.new ssl_cert/server.crt
  echo 'Generated ssl_cert/server.key and ssl_cert/server.crt'
else
  echo 'SSL certificate already covers the current LAN IP.'
fi
"@

Invoke-WslScript $SslScript

Write-Step "Trusting the local HTTPS certificate"
Install-TrustedCertificate (Join-Path $ProjectRootWin "ssl_cert\server.crt")

Write-Step "Creating runtime files if missing"

$runtimeSettings = Join-Path $ProjectRootWin "runtime_settings.yaml"

if (-not (Test-Path $runtimeSettings)) {
@'
# Runtime teleop settings generated by setup
runtime_settings_schema: 2
workspace_scale: "1:1 (Normal)"
gripper_trigger_mode: "Press Trigger to Open"
motion_smoothing: "Balanced"
gripper_speed_mode: "Normal"
'@ | Set-Content -Encoding UTF8 $runtimeSettings

    Write-Ok "Created runtime_settings.yaml"
} else {
    Write-Ok "runtime_settings.yaml already exists"
}

$runtimeDir = Join-Path $ProjectRootWin "_runtime"

if (-not (Test-Path $runtimeDir)) {
    New-Item -ItemType Directory -Path $runtimeDir | Out-Null
    Write-Ok "Created _runtime folder"
}

Write-Step "Updating Run_UI.bat"

$batPath = Join-Path $ProjectRootWin "Run_UI.bat"
# Keep one authoritative launcher template. It verifies an actual interpreter,
# not just the optional py/pyw shim.
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "launcher_templates\Run_UI.bat") -Destination $batPath -Force
Write-Ok "Updated Run_UI.bat from the runtime-verifying template"

$vbsPath = Join-Path $ProjectRootWin "Run_UI.vbs"
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "launcher_templates\Run_UI.vbs") -Destination $vbsPath -Force
Write-Ok "Updated Run_UI.vbs no-console launcher from the template"

$obsoleteDesktopBat = Join-Path $ProjectRootWin "Run_Desktop_UI.bat"
if (Test-Path -LiteralPath $obsoleteDesktopBat) {
    Remove-Item -LiteralPath $obsoleteDesktopBat -Force
    Write-Ok "Removed obsolete desktop launcher"
}

Write-Step "Verifying runtime imports"

Invoke-WslScript @'
set -e
source ~/telerobot-venv-0.6/bin/activate

PY_SITE=$(python3 -c 'import site; print(site.getsitepackages()[0])')
export LD_LIBRARY_PATH=$PY_SITE/cmeel.prefix/lib:$LD_LIBRARY_PATH

python3 -c 'import telerobot; import cv2; import yaml; import aiortc; import aiohttp; import accelerate; import num2words; import scipy; import transformers; import scservo_sdk; import placo'
'@

Write-Step "Setup complete"

if (Test-Path -LiteralPath $script:SetupErrorLog) {
    Remove-Item -LiteralPath $script:SetupErrorLog -Force -ErrorAction SilentlyContinue
}

Write-Host ""
Write-Host "Next steps:" -ForegroundColor Green
Write-Host "1. Plug in the robot arm and cameras."
Write-Host "2. Run Run_UI.vbs for a no-console start; Run_UI.bat remains the visible diagnostic fallback."
Write-Host "3. Use Copy Remote Link to open the dashboard. Windows-store browsers trust it automatically; accept the local certificate once on the Quest."
Write-Host "4. Launch the server, then open the printed https://<PC-IP>:8765 WebXR address."
Write-Host ""



