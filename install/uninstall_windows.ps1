# TeLeRobot Windows + WSL uninstall
# Reverses setup-owned changes while preserving this source tree and user data.

$ErrorActionPreference = "Stop"
$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$ProjectRootWin = $ProjectRoot.Path
$RuntimeDir = Join-Path $ProjectRootWin "_runtime"
$InstallStatePath = Join-Path $RuntimeDir "install_state.json"

function Write-Step($Message) {
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Ok($Message) { Write-Host "[OK] $Message" -ForegroundColor Green }
function Write-Skip($Message) { Write-Host "[SKIP] $Message" -ForegroundColor Yellow }
function Write-Warn($Message) { Write-Host "[WARN] $Message" -ForegroundColor Yellow }

function Ask-YesNo($Message) {
    $answer = Read-Host "$Message [y/N]"
    return -not [string]::IsNullOrWhiteSpace($answer) -and $answer.Trim().ToLower().StartsWith("y")
}

function Convert-ToWslPath($WindowsPath) {
    $full = [System.IO.Path]::GetFullPath($WindowsPath)
    $drive = $full.Substring(0, 1).ToLower()
    $rest = $full.Substring(2).Replace([char]92, '/')
    return "/mnt/$drive$rest"
}

function Get-WslDistros {
    if (-not (Get-Command wsl -ErrorAction SilentlyContinue)) { return @() }
    return @(
        wsl --list --quiet 2>$null |
            ForEach-Object { ($_ -replace "`0", "").Trim() } |
            Where-Object { $_ }
    )
}

function Invoke-WslScript([string]$Distro, [string]$ScriptText) {
    $tempFile = Join-Path $env:TEMP ("telerobot_uninstall_" + [guid]::NewGuid() + ".sh")
    try {
        $clean = ($ScriptText -replace "`r`n", "`n") -replace "`r", "`n"
        [IO.File]::WriteAllText($tempFile, $clean, [Text.UTF8Encoding]::new($false))
        wsl -d $Distro -- bash (Convert-ToWslPath $tempFile)
        if ($LASTEXITCODE -ne 0) { throw "WSL cleanup script failed." }
    } finally {
        if (Test-Path -LiteralPath $tempFile) { Remove-Item -LiteralPath $tempFile -Force }
    }
}

function Stop-TeLeRobotProcesses {
    Write-Step "Stopping TeLeRobot processes"
    $projectPattern = [regex]::Escape($ProjectRootWin)
    $processes = @(
        Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
            Where-Object {
                $_.CommandLine -and $_.CommandLine -match $projectPattern -and
                $_.CommandLine -match "(?:launcher\.headless_windows_main|headless_windows_main\.py|camera_bridge_windows\.py)"
            }
    )
    foreach ($process in $processes) {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Write-Ok "Stopped this folder's supervisor and camera processes"
}

function Remove-FirewallRule([string]$Name) {
    if (-not (Get-NetFirewallRule -DisplayName $Name -ErrorAction SilentlyContinue)) {
        Write-Skip "Firewall rule not found: $Name"
        return
    }
    try {
        Remove-NetFirewallRule -DisplayName $Name -ErrorAction Stop
    } catch {
        $command = "Remove-NetFirewallRule -DisplayName '$Name'"
        Start-Process PowerShell -Verb RunAs -Wait -ArgumentList "-NoProfile -ExecutionPolicy Bypass -Command `"$command`""
    }
    if (Get-NetFirewallRule -DisplayName $Name -ErrorAction SilentlyContinue) {
        throw "Could not remove setup-owned firewall rule: $Name"
    } else {
        Write-Ok "Removed firewall rule: $Name"
    }
}

function Remove-OwnedTrustedCertificate($State) {
    if (-not $State -or -not [bool]$State.certificate_trust_created) {
        Write-Skip "No TeLeRobot-owned trusted certificate recorded"
        return
    }

    $thumbprint = [string]$State.trusted_certificate_thumbprint
    if ([string]::IsNullOrWhiteSpace($thumbprint)) {
        Write-Skip "No TeLeRobot certificate thumbprint recorded"
        return
    }

    $normalized = $thumbprint.Replace(" ", "").ToUpperInvariant()
    $store = [System.Security.Cryptography.X509Certificates.X509Store]::new(
        "Root",
        [System.Security.Cryptography.X509Certificates.StoreLocation]::CurrentUser
    )
    try {
        $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadWrite)
        $matches = @($store.Certificates | Where-Object { $_.Thumbprint -eq $normalized })
        foreach ($certificate in $matches) { $store.Remove($certificate) }
        if ($matches.Count -gt 0) {
            Write-Ok "Removed the TeLeRobot HTTPS certificate from Windows trust"
        } else {
            Write-Skip "TeLeRobot trusted certificate was already absent"
        }
    } finally {
        $store.Close()
    }
}

function Remove-GeneratedProjectState {
    Write-Step "Removing generated application state"
    foreach ($name in @("config.yaml", "runtime_settings.yaml")) {
        $path = Join-Path $ProjectRootWin $name
        if (Test-Path -LiteralPath $path) {
            Remove-Item -LiteralPath $path -Force
            Write-Ok "Removed $name"
        }
    }

    $sslDir = Join-Path $ProjectRootWin "ssl_cert"
    if (Test-Path -LiteralPath $sslDir) {
        Remove-Item -LiteralPath $sslDir -Recurse -Force
        Write-Ok "Removed generated HTTPS certificates"
    }

    $cacheDirs = @(
        Get-ChildItem -LiteralPath $ProjectRootWin -Recurse -Directory -Force -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -in @("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache") }
    )
    foreach ($directory in $cacheDirs) {
        Remove-Item -LiteralPath $directory.FullName -Recurse -Force -ErrorAction SilentlyContinue
    }

    if (Test-Path -LiteralPath $RuntimeDir) {
        Remove-Item -LiteralPath $RuntimeDir -Recurse -Force
        Write-Ok "Removed the dedicated Windows environment and runtime files"
    }
}

Write-Host "TeLeRobot uninstall" -ForegroundColor Cyan
Write-Host "This removes the installed environment and restores setup-owned system changes."
Write-Host "The source code is always preserved. You will choose separately whether user data is deleted."
if (-not (Ask-YesNo "Continue with TeLeRobot uninstall?")) {
    Write-Skip "Uninstall cancelled"
    exit 0
}

$state = $null
if (Test-Path -LiteralPath $InstallStatePath) {
    try {
        $state = Get-Content -LiteralPath $InstallStatePath -Raw | ConvertFrom-Json
        if (($state.PSObject.Properties.Name -contains "platform") -and $state.platform -ne "windows_wsl") {
            throw "The installation receipt belongs to another platform."
        }
    } catch {
        throw "The TeLeRobot install-state file is unreadable or belongs to another platform. Rerun the matching setup to repair it before uninstalling."
    }
} else {
    Write-Warn "No ownership manifest was found. Only project-local state will be removed; shared system components will be preserved."
}

Stop-TeLeRobotProcesses
Remove-OwnedTrustedCertificate $state

$distros = Get-WslDistros
$distro = if ($state) {
    if ($state.selected_wsl_distro -in $distros) {
        [string]$state.selected_wsl_distro
    } else {
        $null
    }
} else {
    @($distros | Where-Object { $_ -match '^Ubuntu' } | Select-Object -First 1)[0]
}
$ubuntuOwned = $state -and [bool]$state.ubuntu_installed

Write-Step "Optional TeLeRobot user-data removal"
$datasetsPath = Join-Path $ProjectRootWin "datasets"
$removeDatasets = Ask-YesNo "Permanently delete all project datasets at '$datasetsPath'?"
$removeTrainingOutputs = Ask-YesNo "Permanently delete WSL training outputs at '~/telerobot_outputs'?"
$removeCalibration = Ask-YesNo "Permanently delete the saved SO-follower robot calibration?"

$removeOwnedDistro = $false
if ($ubuntuOwned -and $distro) {
    Write-Warn "Setup installed WSL distro '$distro'. Unregistering it deletes its entire Linux filesystem, including any non-TeLeRobot files added later."
    if ($removeTrainingOutputs -and $removeCalibration -and (Ask-YesNo "Also unregister setup-owned WSL distro '$distro' completely?")) {
        $typedDistro = Read-Host "Type the distro name exactly to confirm: $distro"
        $removeOwnedDistro = $typedDistro -eq $distro
        if (-not $removeOwnedDistro) { Write-Skip "Distro name did not match; preserving $distro" }
    } elseif (-not $removeTrainingOutputs -or -not $removeCalibration) {
        Write-Skip "Preserving $distro because WSL training outputs or calibration were kept"
    }
}

if ($distro) {
    wsl -d $distro -- bash -lc "pkill -f '[t]elerobot\.cli' 2>/dev/null || true"
    Write-Ok "Stopped TeLeRobot processes in $distro"
}

Write-Step "Undoing TeLeRobot USB sharing"
$usbOwnershipPath = Join-Path $RuntimeDir "usbipd_owned_buses.json"
if ((Get-Command usbipd -ErrorAction SilentlyContinue) -and (Test-Path -LiteralPath $usbOwnershipPath)) {
    $ownedUsb = Get-Content -LiteralPath $usbOwnershipPath -Raw | ConvertFrom-Json
    foreach ($bus in @($ownedUsb.buses)) {
        if ($bus -match '^\d+-\d+$') {
            usbipd detach --busid $bus 2>$null | Out-Null
            usbipd unbind --busid $bus 2>$null | Out-Null
            Write-Ok "Removed TeLeRobot USB sharing for BUSID $bus"
        }
    }
} else {
    Write-Skip "No TeLeRobot-owned USB bindings recorded"
}

if ($distro) {
    Write-Step "Removing the TeLeRobot WSL environment"
    Invoke-WslScript $distro @'
set -e
rm -rf -- "$HOME/telerobot-venv-0.6"
echo 'Removed the TeLeRobot WSL virtual environment.'
'@

    Invoke-WslScript $distro @'
set -e
optional_root="$HOME/.local/share/telerobot/optional-policies"
if [ -L "$optional_root" ]; then
  echo 'ERROR: refusing a symlinked optional policy environment root.' >&2; exit 1
fi
if [ -e "$optional_root" ]; then
  case "$(realpath -m -- "$optional_root")" in
    "$HOME/.local/share/telerobot/optional-policies") rm -rf -- "$optional_root" ;;
    *) echo 'ERROR: refusing unexpected optional policy environment root.' >&2; exit 1 ;;
  esac
fi
echo 'Removed TeLeRobot optional policy environments.'
'@

    if ($removeTrainingOutputs) {
        Invoke-WslScript $distro @'
set -e
rm -rf -- "$HOME/telerobot_outputs"
echo 'Removed TeLeRobot WSL training outputs.'
'@
    }

    if ($removeCalibration) {
        Invoke-WslScript $distro @'
set -e
rm -rf -- "$HOME/.cache/huggingface/lerobot/calibration/robots/so_follower"
echo 'Removed SO-follower robot calibration.'
'@
    }
}

$ownedWslPackages = if ($state) { @($state.wsl_packages_installed) } else { @() }
if ($distro -and -not $removeOwnedDistro -and $ownedWslPackages.Count -gt 0) {
    $safePackages = @($ownedWslPackages | Where-Object { $_ -match '^[a-z0-9.+-]+$' })
    if ($safePackages.Count -gt 0) {
        Write-Step "Removing WSL packages installed specifically for TeLeRobot"
        $packageText = $safePackages -join ' '
        Invoke-WslScript $distro "set -e`nsudo apt-get remove --purge -y $packageText`nsudo apt-get autoremove --purge -y`n"
    }
}

Write-Step "Restoring Windows network configuration"
$ownedFirewallRules = if ($state) { @($state.firewall_rules_created) } else { @() }
foreach ($rule in $ownedFirewallRules) { Remove-FirewallRule ([string]$rule) }

if ($state -and [bool]$state.wslconfig_changed) {
    $wslConfig = Join-Path $env:USERPROFILE ".wslconfig"
    if ([bool]$state.wslconfig_existed) {
        $bytes = [Convert]::FromBase64String([string]$state.wslconfig_content_base64)
        [IO.File]::WriteAllBytes($wslConfig, $bytes)
        Write-Ok "Restored the original .wslconfig exactly"
    } elseif (Test-Path -LiteralPath $wslConfig) {
        Remove-Item -LiteralPath $wslConfig -Force
        Write-Ok "Removed .wslconfig created by TeLeRobot setup"
    }
    wsl --shutdown
}

if ($state -and [bool]$state.default_wsl_changed -and $state.previous_default_wsl_distro -in $distros) {
    wsl --set-default ([string]$state.previous_default_wsl_distro)
    if ($LASTEXITCODE -eq 0) { Write-Ok "Restored the previous default WSL distro" }
}

if ($removeOwnedDistro -and $distro) {
    Write-Step "Removing the Ubuntu distro installed by TeLeRobot setup"
    wsl --terminate $distro 2>$null
    wsl --unregister $distro
    if ($LASTEXITCODE -ne 0) { throw "Could not remove setup-owned WSL distro: $distro" }
    Write-Ok "Removed setup-owned WSL distro: $distro"
}

if ($removeDatasets -and (Test-Path -LiteralPath $datasetsPath)) {
    $resolvedDatasets = (Resolve-Path -LiteralPath $datasetsPath).Path
    $expectedDatasets = [IO.Path]::GetFullPath((Join-Path $ProjectRootWin "datasets"))
    if ($resolvedDatasets -ne $expectedDatasets -or (Split-Path -Parent $resolvedDatasets) -ne $ProjectRootWin) {
        throw "Refusing to remove an unexpected datasets path: $resolvedDatasets"
    }
    Remove-Item -LiteralPath $resolvedDatasets -Recurse -Force
    Write-Ok "Removed project datasets"
}

if ($state -and [bool]$state.usbipd_installed) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "winget is required to remove setup-owned usbipd-win."
    }
    Write-Step "Removing usbipd-win installed by TeLeRobot setup"
    winget uninstall --id dorssel.usbipd-win --exact
    if ($LASTEXITCODE -ne 0) { throw "usbipd-win removal did not complete" }
}

if ($state -and [bool]$state.windows_python_installed) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "winget is required to remove setup-owned Windows Python."
    }
    Write-Step "Removing Windows Python installed by TeLeRobot setup"
    winget uninstall -e --id Python.Python.3.12
    if ($LASTEXITCODE -ne 0) { throw "Windows Python removal did not complete" }
}

Remove-GeneratedProjectState

Write-Step "Uninstall complete"
Write-Ok "TeLeRobot is off; the source code was preserved."
