<#
.SYNOPSIS
    Installs or uninstalls the muse-mcp server for Antigravity, Claude Code, and Codex/ChatGPT.

.EXAMPLE
    .\install.ps1
    .\install.ps1 -Targets antigravity,claude,codex -AutoDelegate on
    .\install.ps1 -Targets claude -DryRun
    .\install.ps1 -Uninstall -Targets all
#>
[CmdletBinding()]
param(
    [string]$Targets = "all",
    [string]$InstallDir = "",
    [int]$TimeoutSeconds = 1860,
    [ValidateSet("keep", "on", "off")]
    [string]$AutoDelegate = "keep",
    [switch]$SkipTests,
    [switch]$Uninstall,
    [switch]$RemoveDir,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Error "Python 3.11+ is required on PATH. Install Python and try again."
    exit 1
}

$installer = Join-Path $PSScriptRoot "install.py"
$argsList = @($installer, "--targets", $Targets, "--timeout-seconds", "$TimeoutSeconds", "--auto-delegate", $AutoDelegate)

if ($InstallDir) { $argsList += @("--install-dir", $InstallDir) }
if ($SkipTests)  { $argsList += "--skip-tests" }
if ($Uninstall)  { $argsList += "--uninstall" }
if ($RemoveDir)  { $argsList += "--remove-dir" }
if ($DryRun)     { $argsList += "--dry-run" }

& $py.Source @argsList
exit $LASTEXITCODE
