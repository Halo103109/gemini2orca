<#
.SYNOPSIS
    Gemini2Orca: Zero-config local-to-remote Orca sanitized handoff bridge.
    Automatically inherits local Orca Desktop, Git, and GitHub CLI login states
    and discovers the active repository, branch, remote Orca environment, and repo.
    Compatible with Windows PowerShell 5.1.

.EXAMPLE
    orca_handoff.cmd doctor
    orca_handoff.cmd status
    orca_handoff.cmd ensure-label
    orca_handoff.cmd dispatch -Title "Fix canvas clipping" -BodyFile .\issue.md -DryRun
    orca_handoff.cmd dispatch -Title "Fix canvas clipping" -BodyFile .\issue.md -Agent claude
    orca_handoff.cmd dispatch -Title "Fix canvas clipping" -Body "Steps..." -NoIssue
    orca_handoff.cmd read -Session orca_session_id:<uuid>
    orca_handoff.cmd reply -Session orca_session_id:<uuid> -Message "Retest found ..."
    orca_handoff.cmd reply -Session orca_session_id:<uuid> -MessageFile .\retest-report.md
    orca_handoff.cmd approve -Session orca_session_id:<uuid> -IssueNumber 7 -Message "Local live retest passed"
    orca_handoff.cmd approve -Session orca_session_id:<uuid> -IssueNumber 7 -MessageFile .\verify-summary.md
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("doctor", "status", "ensure-label", "dispatch", "read", "reply", "approve")]
    [string]$Action = "status",

    [string]$RepoPath = "",
    [string]$Title = "",
    [string]$Body = "",
    [string]$BodyFile = "",
    [string]$Name = "",
    [string]$Agent = "",
    [string]$Model = "",
    [string]$Effort = "",
    [string]$BaseBranch = "",
    [string]$Label = "",
    [string]$IssueNumber = "",
    [string]$GithubRemote = "",
    [string]$GithubRepo = "",
    [string]$OrcaEnv = "",
    [string]$OrcaRepo = "",
    [string]$Session = "",
    [string]$Message = "",
    [string]$MessageFile = "",
    [int]$Limit = 10,
    [switch]$Now,
    [switch]$NoIssue,
    [switch]$IssueOnly,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:LC_ALL = "C.UTF-8"

function Get-JsonProp {
    param($Obj, [string]$PropName)
    if ($null -eq $Obj) { return $null }
    $prop = $Obj.PSObject.Properties[$PropName]
    if ($null -eq $prop) { return $null }
    return $prop.Value
}

function Read-OptionalJson {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return $null }
    try {
        $raw = Get-Content -Path $Path -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json)
    } catch {
        Write-Warning "Failed to parse optional config '$Path': $($_.Exception.Message)"
        return $null
    }
}

function Resolve-RepoRoot {
    param([string]$RequestedPath)
    $startDir = if ([string]::IsNullOrWhiteSpace($RequestedPath)) { (Get-Location).Path } else { (Resolve-Path $RequestedPath).Path }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $top = (& git -C $startDir rev-parse --show-toplevel 2>$null | Out-String).Trim()
        if ($LASTEXITCODE -eq 0 -and $top) {
            return ($top -replace '/', '\')
        }
        return $startDir
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Invoke-GitCapture {
    param([string]$WorkingDir, [string[]]$ArgList)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & git -C $WorkingDir -c core.quotepath=false @ArgList 2>&1
        return [PSCustomObject]@{
            ExitCode = $LASTEXITCODE
            Lines    = @($out | ForEach-Object { $_.ToString() })
        }
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Resolve-PythonExe {
    param([string]$RepoRoot)
    $candidates = @(
        (Join-Path $RepoRoot ".venv\Scripts\python.exe"),
        (Join-Path $RepoRoot ".venv312\Scripts\python.exe"),
        (Join-Path $RepoRoot "venv\Scripts\python.exe")
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { return (Resolve-Path $c).Path }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Invoke-NativeSafe {
    param([string]$ExePath, [string[]]$ArgList, [string]$RepoRoot)
    $py = Resolve-PythonExe -RepoRoot $RepoRoot
    if (-not $py) {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $out = & $ExePath @ArgList 2>&1
            return @{ ExitCode = $LASTEXITCODE; Output = @($out | ForEach-Object { $_.ToString() }) }
        } finally {
            $ErrorActionPreference = $prev
        }
    }
    $tmp = [System.IO.Path]::GetTempFileName()
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    try {
        $allArgs = New-Object System.Collections.ArrayList
        [void]$allArgs.Add($ExePath)
        foreach ($a in $ArgList) { [void]$allArgs.Add($a) }
        [System.IO.File]::WriteAllText($tmp, (ConvertTo-Json -InputObject @($allArgs) -Depth 3), $utf8NoBom)
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $out = & $py -c "import json, subprocess, sys; args = json.load(open(sys.argv[1], encoding='utf-8')); sys.exit(subprocess.call(args))" $tmp 2>&1
            return @{ ExitCode = $LASTEXITCODE; Output = @($out | ForEach-Object { $_.ToString() }) }
        } finally {
            $ErrorActionPreference = $prev
        }
    } finally {
        Remove-Item -Force $tmp -ErrorAction SilentlyContinue
    }
}

function Resolve-OrcaExe {
    $cmd = Get-Command orca -ErrorAction SilentlyContinue
    if ($cmd -and ($cmd.Source -notmatch '(?i)\\Programs\\orca\\orca\.exe$')) {
        return $cmd.Source
    }
    $fallbacks = @(
        (Join-Path $env:LOCALAPPDATA "Programs\orca\resources\bin\orca.exe"),
        (Join-Path $env:USERPROFILE ".local\bin\orca.exe")
    )
    foreach ($f in $fallbacks) {
        if (Test-Path $f) { return $f }
    }
    return $null
}

function Resolve-GhExe {
    $cmd = Get-Command gh -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $fallback = "C:\Program Files\GitHub CLI\gh.exe"
    if (Test-Path $fallback) { return $fallback }
    return $null
}

function Test-GhLoggedIn {
    param([string]$GhExe)
    if (-not $GhExe) { return $false }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $null = & $GhExe auth status 2>&1
        return ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Invoke-OrcaJson {
    param([string]$OrcaExe, [string[]]$ArgList)
    if (-not $OrcaExe) { return $null }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $raw = (& $OrcaExe @ArgList 2>$null | Out-String).Trim()
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json)
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Parse-GithubSlugFromUrl {
    param([string]$Url)
    if ([string]::IsNullOrWhiteSpace($Url)) { return "" }
    if ($Url -match 'github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$') {
        return $Matches[1]
    }
    return ""
}

function Discover-MirrorRemoteAndRepo {
    param([string]$RepoRoot, [string]$PreferredRemote)
    $res = Invoke-GitCapture -WorkingDir $RepoRoot -ArgList @("remote", "-v")
    if ($res.ExitCode -ne 0) {
        return @{ Remote = ""; RepoSlug = ""; Url = "" }
    }
    $remotes = [ordered]@{}
    foreach ($line in $res.Lines) {
        if ($line -match '^(\S+)\s+(\S+)\s+\(fetch\)$') {
            $remotes[$Matches[1]] = $Matches[2]
        }
    }
    if ($PreferredRemote -and $remotes.Contains($PreferredRemote)) {
        $url = [string]$remotes[$PreferredRemote]
        return @{ Remote = $PreferredRemote; RepoSlug = (Parse-GithubSlugFromUrl -Url $url); Url = $url }
    }
    if ($remotes.Contains("github")) {
        $url = [string]$remotes["github"]
        return @{ Remote = "github"; RepoSlug = (Parse-GithubSlugFromUrl -Url $url); Url = $url }
    }
    foreach ($k in $remotes.Keys) {
        $slug = Parse-GithubSlugFromUrl -Url ([string]$remotes[$k])
        if ($slug) {
            return @{ Remote = $k; RepoSlug = $slug; Url = [string]$remotes[$k] }
        }
    }
    return @{ Remote = ""; RepoSlug = ""; Url = "" }
}

function Discover-OrcaEnv {
    param([string]$OrcaExe)
    $resp = Invoke-OrcaJson -OrcaExe $OrcaExe -ArgList @("environment", "list", "--json")
    if (-not $resp -or -not (Get-JsonProp $resp "ok")) {
        return @{ Name = ""; All = @(); Source = "none" }
    }
    $result = Get-JsonProp $resp "result"
    $envs = @(Get-JsonProp $result "environments")
    if ($envs.Count -eq 0) {
        return @{ Name = ""; All = @(); Source = "none" }
    }
    $sorted = @($envs | Sort-Object {
        $lu = Get-JsonProp $_ "lastUsedAt"
        if ($null -ne $lu) { [int64]$lu } else { 0 }
    } -Descending)
    $chosen = [string](Get-JsonProp $sorted[0] "name")
    $names = @($sorted | ForEach-Object { [string](Get-JsonProp $_ "name") })
    return @{ Name = $chosen; All = $names; Source = if ($envs.Count -eq 1) { "auto (sole env)" } else { "auto (most recent)" } }
}

function Discover-OrcaRepo {
    param([string]$OrcaExe, [string]$EnvName, [string]$GithubSlug, [string]$RepoRoot)
    if (-not $OrcaExe -or -not $EnvName) {
        return @{ Selector = ""; DisplayName = ""; All = @(); Source = "none" }
    }
    $resp = Invoke-OrcaJson -OrcaExe $OrcaExe -ArgList @("repo", "list", "--environment", $EnvName, "--json")
    if (-not $resp -or -not (Get-JsonProp $resp "ok")) {
        return @{ Selector = ""; DisplayName = ""; All = @(); Source = "none" }
    }
    $result = Get-JsonProp $resp "result"
    $repos = @(Get-JsonProp $result "repos")
    if ($repos.Count -eq 0) {
        return @{ Selector = ""; DisplayName = ""; All = @(); Source = "none" }
    }
    $allNames = @($repos | ForEach-Object { [string](Get-JsonProp $_ "displayName") })
    $slugLower = if ($GithubSlug) { $GithubSlug.ToLowerInvariant() } else { "" }
    $shortLower = if ($slugLower -and $slugLower.Contains("/")) { ($slugLower -split "/")[-1] } else { "" }
    $dirLower = (Split-Path $RepoRoot -Leaf).ToLowerInvariant()

    # Pass 1: exact owner/repo match via repoIcon.label or gitRemoteIdentity
    if ($slugLower) {
        foreach ($r in $repos) {
            $icon = Get-JsonProp $r "repoIcon"
            $iconLabel = [string](Get-JsonProp $icon "label")
            $ident = Get-JsonProp $r "gitRemoteIdentity"
            $remoteUrl = [string](Get-JsonProp $ident "remoteUrl")
            $canon = [string](Get-JsonProp $ident "canonicalKey")
            if (($iconLabel -and $iconLabel.ToLowerInvariant() -eq $slugLower) -or
                ($remoteUrl -and $remoteUrl.ToLowerInvariant().Contains($slugLower)) -or
                ($canon -and $canon.ToLowerInvariant().Contains($slugLower))) {
                $dn = [string](Get-JsonProp $r "displayName")
                return @{ Selector = "name:$dn"; DisplayName = $dn; All = $allNames; Source = "auto (matched mirror slug)" }
            }
        }
    }
    # Pass 2: displayName matches mirror short name or local folder name
    foreach ($needle in @($shortLower, $dirLower)) {
        if (-not $needle) { continue }
        foreach ($r in $repos) {
            $dn = [string](Get-JsonProp $r "displayName")
            if ($dn -and $dn.ToLowerInvariant() -eq $needle) {
                return @{ Selector = "name:$dn"; DisplayName = $dn; All = $allNames; Source = "auto (matched repo name)" }
            }
        }
    }
    # Pass 3: only one repo registered on remote Orca environment
    if ($repos.Count -eq 1) {
        $dn = [string](Get-JsonProp $repos[0] "displayName")
        return @{ Selector = "name:$dn"; DisplayName = $dn; All = $allNames; Source = "auto (sole remote repo)" }
    }
    return @{ Selector = ""; DisplayName = ""; All = $allNames; Source = "ambiguous" }
}

function Assert-SanitizedText {
    param([string]$Text, [string]$FieldName, [string[]]$ExtraPatterns = @())
    if ([string]::IsNullOrWhiteSpace($Text)) { return }
    $rules = @(
        @{ Name = "Private 172.16-31 IP"; Pattern = '\b172\.(1[6-9]|2[0-9]|3[0-1])\.\d{1,3}\.\d{1,3}\b' },
        @{ Name = "Private 10.x IP";      Pattern = '\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b' },
        @{ Name = "Private 192.168 IP";   Pattern = '\b192\.168\.\d{1,3}\.\d{1,3}\b' },
        @{ Name = "Private key block";    Pattern = '-----BEGIN [A-Z ]*PRIVATE KEY-----' },
        @{ Name = "Credential assignment"; Pattern = '(?i)\b(DATABASE_URL|DB_SECRET_KEY|LLM_API_KEY|MINIO_SECRET_KEY|PG_PASSWORD|API_KEY|SECRET_KEY|ACCESS_TOKEN)\s*=\s*\S+' },
        @{ Name = "Private SSH Git URL";  Pattern = '(?i)ssh://git@(172\.|10\.|192\.168\.|localhost|[^/\s]+\.(local|internal))' },
        @{ Name = "Private wheel file";   Pattern = '(?i)\b[\w.-]+\.whl\b' }
    )
    foreach ($ep in $ExtraPatterns) {
        if (-not [string]::IsNullOrWhiteSpace($ep)) {
            $rules += @{ Name = "Custom redact pattern"; Pattern = $ep }
        }
    }
    $hits = @()
    foreach ($r in $rules) {
        if ($Text -match $r.Pattern) {
            $hits += ($r.Name + " (" + $Matches[0] + ")")
        }
    }
    if ($hits.Count -gt 0) {
        throw ("SANITIZATION ABORT in " + $FieldName + ": potential internal/sensitive content detected: " + ($hits -join "; ") + ". Redact before sending to Orca/GitHub.")
    }
}

function Make-Slug {
    param([string]$Raw)
    $ascii = ($Raw.ToLowerInvariant() -replace '[^a-z0-9]+', '-').Trim('-')
    if (-not $ascii) { $ascii = "task" }
    if ($ascii.Length -gt 28) { $ascii = $ascii.Substring(0, 28).Trim('-') }
    return ($ascii + "-" + (Get-Date -Format "MMddHHmm"))
}

# --- Resolve Context & Config (CLI > Project local > Global local > Auto-discovery) ---
$RepoRoot = Resolve-RepoRoot -RequestedPath $RepoPath
$GlobalCfgPath = Join-Path $env:USERPROFILE ".gemini\config\gemini2orca.local.json"
$ProjectCfgPath = Join-Path $RepoRoot ".git\gemini2orca.local.json"
$GlobalCfg = Read-OptionalJson -Path $GlobalCfgPath
$ProjectCfg = Read-OptionalJson -Path $ProjectCfgPath

function Resolve-Setting {
    param([string]$CliVal, [string]$PropName, [string]$DefaultVal = "")
    if (-not [string]::IsNullOrWhiteSpace($CliVal)) { return $CliVal.Trim() }
    $pVal = Get-JsonProp $ProjectCfg $PropName
    if ($null -ne $pVal -and -not [string]::IsNullOrWhiteSpace([string]$pVal)) { return ([string]$pVal).Trim() }
    $gVal = Get-JsonProp $GlobalCfg $PropName
    if ($null -ne $gVal -and -not [string]::IsNullOrWhiteSpace([string]$gVal)) { return ([string]$gVal).Trim() }
    return $DefaultVal
}

$ExtraPatterns = @()
foreach ($cfg in @($GlobalCfg, $ProjectCfg)) {
    $arr = Get-JsonProp $cfg "extra_redact_patterns"
    if ($null -ne $arr) {
        foreach ($item in @($arr)) {
            if (-not [string]::IsNullOrWhiteSpace([string]$item)) { $ExtraPatterns += [string]$item }
        }
    }
}

$OrcaExe = Resolve-OrcaExe
$GhExe = Resolve-GhExe

# Git branch & mirror remote discovery
$curBranchRes = Invoke-GitCapture -WorkingDir $RepoRoot -ArgList @("rev-parse", "--abbrev-ref", "HEAD")
$DetectedBranch = if ($curBranchRes.ExitCode -eq 0 -and $curBranchRes.Lines.Count -gt 0) { ($curBranchRes.Lines -join "").Trim() } else { "" }
$ResolvedBaseBranch = Resolve-Setting -CliVal $BaseBranch -PropName "base_branch" -DefaultVal $(if ($DetectedBranch -and $DetectedBranch -ne "HEAD") { $DetectedBranch } else { "main" })

$PreferredRemote = Resolve-Setting -CliVal $GithubRemote -PropName "github_remote" -DefaultVal ""
$DiscoveredMirror = Discover-MirrorRemoteAndRepo -RepoRoot $RepoRoot -PreferredRemote $PreferredRemote
$ResolvedGithubRepo = Resolve-Setting -CliVal $GithubRepo -PropName "github_repo" -DefaultVal $DiscoveredMirror.RepoSlug

$ConfiguredEnv = Resolve-Setting -CliVal $OrcaEnv -PropName "orca_env" -DefaultVal ""
$EnvInfo = if ($ConfiguredEnv) { @{ Name = $ConfiguredEnv; All = @($ConfiguredEnv); Source = "config/arg" } } else { Discover-OrcaEnv -OrcaExe $OrcaExe }
$ResolvedOrcaEnv = $EnvInfo.Name

$ConfiguredRepo = Resolve-Setting -CliVal $OrcaRepo -PropName "orca_repo" -DefaultVal ""
$RepoInfo = if ($ConfiguredRepo) { @{ Selector = $ConfiguredRepo; DisplayName = $ConfiguredRepo; All = @($ConfiguredRepo); Source = "config/arg" } } else { Discover-OrcaRepo -OrcaExe $OrcaExe -EnvName $ResolvedOrcaEnv -GithubSlug $ResolvedGithubRepo -RepoRoot $RepoRoot }
$ResolvedOrcaRepo = $RepoInfo.Selector

$ResolvedAgent = Resolve-Setting -CliVal $Agent -PropName "agent" -DefaultVal "claude"
$ResolvedLabel = Resolve-Setting -CliVal $Label -PropName "label" -DefaultVal "orca-fix"

function Resolve-VerifySetting {
    param([string]$PropName)
    foreach ($cfg in @($ProjectCfg, $GlobalCfg)) {
        $vObj = Get-JsonProp $cfg "verify"
        if ($null -ne $vObj) {
            $val = Get-JsonProp $vObj $PropName
            if ($null -ne $val -and -not [string]::IsNullOrWhiteSpace([string]$val)) {
                return ([string]$val).Trim()
            }
        }
    }
    return ""
}

$VerifyOfflineCmd    = Resolve-VerifySetting -PropName "offline_cmd"
$VerifyLiveHealthCmd = Resolve-VerifySetting -PropName "live_health_cmd"
$VerifyRemoteTestCmd = Resolve-VerifySetting -PropName "remote_test_cmd"
$VerifyBackendUrl    = Resolve-VerifySetting -PropName "backend_url"
$VerifyFrontendUrl   = Resolve-VerifySetting -PropName "frontend_url"

function Assert-OrcaReady {
    if (-not $OrcaExe) {
        throw "orca.exe not found. Ensure Orca Desktop is installed and logged in."
    }
    if (-not $ResolvedOrcaEnv) {
        throw "No paired remote Orca environment discovered. Pair one in Orca Desktop or pass -OrcaEnv / set 'orca_env' in $GlobalCfgPath."
    }
}

switch ($Action) {
    "doctor" {
        $repoMode = if (-not $DiscoveredMirror.Remote) {
            "Local only (no GitHub remote detected)"
        } elseif ($DiscoveredMirror.Remote -eq "origin") {
            "Single-remote GitHub (origin; sync_mirror not required)"
        } else {
            "Dual-remote sanitized mirror (origin + $($DiscoveredMirror.Remote))"
        }
        Write-Host "=== Gemini2Orca Environment & Login-State Doctor ===" -ForegroundColor Cyan
        Write-Host ("Repo Root          : " + $RepoRoot)
        Write-Host ("Repo Mode          : " + $repoMode)
        Write-Host ("Base Branch        : " + $ResolvedBaseBranch + $(if ($DetectedBranch) { " (detected HEAD: $DetectedBranch)" } else { "" }))
        Write-Host ("Mirror Remote      : " + $(if ($DiscoveredMirror.Remote) { "$($DiscoveredMirror.Remote) -> $($DiscoveredMirror.Url)" } else { "<none detected>" }))
        Write-Host ("GitHub Repo Slug   : " + $(if ($ResolvedGithubRepo) { $ResolvedGithubRepo } else { "<not detected; pass -GithubRepo or add github remote>" }))
        Write-Host ("Default Agent      : " + $ResolvedAgent)
        Write-Host ("Issue Label        : " + $ResolvedLabel)
        Write-Host ("Global Override    : " + $(if (Test-Path $GlobalCfgPath) { "$GlobalCfgPath (loaded)" } else { "$GlobalCfgPath (not set, using auto-discovery)" }))
        Write-Host ("Project Override   : " + $(if (Test-Path $ProjectCfgPath) { "$ProjectCfgPath (loaded)" } else { "$ProjectCfgPath (not set, using auto-discovery)" }))
        Write-Host ""

        Write-Host "--- 1. Local Orca Client (inherited login state) ---" -ForegroundColor Cyan
        if (-not $OrcaExe) {
            Write-Host "[MISSING] orca.exe not found. Install Orca Desktop first." -ForegroundColor Red
        } else {
            Write-Host ("[OK] CLI Binary    : " + $OrcaExe) -ForegroundColor Green
            $st = Invoke-OrcaJson -OrcaExe $OrcaExe -ArgList @("status", "--json")
            if ($st -and (Get-JsonProp $st "ok")) {
                Write-Host "[OK] Orca Runtime  : reachable (reusing local Orca Desktop login)" -ForegroundColor Green
            } else {
                Write-Host "[WARN] Orca Runtime did not respond to 'orca status --json'. Ensure Orca Desktop is running & signed in." -ForegroundColor Yellow
            }
            if ($ResolvedOrcaEnv) {
                Write-Host ("[OK] Orca Env      : " + $ResolvedOrcaEnv + " [" + $EnvInfo.Source + "]" + $(if ($EnvInfo.All.Count -gt 1) { " (all: " + ($EnvInfo.All -join ", ") + ")" } else { "" })) -ForegroundColor Green
            } else {
                Write-Host "[WARN] Orca Env    : no paired remote environment found. Pair one in Orca Desktop first." -ForegroundColor Yellow
            }
            if ($ResolvedOrcaRepo) {
                Write-Host ("[OK] Orca Repo     : " + $ResolvedOrcaRepo + " [" + $RepoInfo.Source + "]") -ForegroundColor Green
            } else {
                Write-Host ("[WARN] Orca Repo   : could not uniquely match repo on '$ResolvedOrcaEnv'. Available: " + ($RepoInfo.All -join ", ")) -ForegroundColor Yellow
            }
        }

        Write-Host ""
        Write-Host "--- 2. Local GitHub CLI (inherited keyring login) ---" -ForegroundColor Cyan
        if (-not $GhExe) {
            Write-Host "[OPTIONAL] gh CLI not installed (dispatch still works with -NoIssue)." -ForegroundColor Yellow
        } elseif (Test-GhLoggedIn -GhExe $GhExe) {
            Write-Host ("[OK] gh CLI        : logged in (" + $GhExe + ")") -ForegroundColor Green
            $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
            try { (& $GhExe auth status 2>&1) | Select-Object -First 3 | ForEach-Object { Write-Host ("     " + $_) } } finally { $ErrorActionPreference = $prev }
        } else {
            Write-Host "[OPTIONAL] gh CLI is installed but not logged in. Run 'gh auth login' once for GitHub Issues, or use -NoIssue." -ForegroundColor Yellow
        }

        Write-Host ""
        Write-Host "--- 3. Project Verification Config (optional) ---" -ForegroundColor Cyan
        if ($VerifyOfflineCmd -or $VerifyLiveHealthCmd -or $VerifyRemoteTestCmd -or $VerifyBackendUrl -or $VerifyFrontendUrl) {
            if ($VerifyOfflineCmd)    { Write-Host ("  offline_cmd      : " + $VerifyOfflineCmd) }
            if ($VerifyLiveHealthCmd) { Write-Host ("  live_health_cmd  : " + $VerifyLiveHealthCmd) }
            if ($VerifyRemoteTestCmd) { Write-Host ("  remote_test_cmd  : " + $VerifyRemoteTestCmd) }
            if ($VerifyBackendUrl)    { Write-Host ("  backend_url      : " + $VerifyBackendUrl) }
            if ($VerifyFrontendUrl)   { Write-Host ("  frontend_url     : " + $VerifyFrontendUrl) }
        } else {
            Write-Host "  (not configured — verify-live will auto-detect from project files or ask user)"
        }
    }

    "status" {
        Assert-OrcaReady
        Write-Host "=== Orca Local Client Status ===" -ForegroundColor Cyan
        & $OrcaExe status

        Write-Host ""
        Write-Host ("=== Orca Remote (" + $ResolvedOrcaEnv + ") Worktrees (target repo: " + $(if ($ResolvedOrcaRepo) { $ResolvedOrcaRepo } else { "<auto>" }) + ") ===") -ForegroundColor Cyan
        $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
        try {
            $psOut = & $OrcaExe worktree ps --environment $ResolvedOrcaEnv --limit 15 2>&1
            $psOut | ForEach-Object { Write-Host $_ }
        } finally {
            $ErrorActionPreference = $prev
        }

        Write-Host ""
        Write-Host ("=== GitHub CLI & Open '" + $ResolvedLabel + "' Issues (" + $(if ($ResolvedGithubRepo) { $ResolvedGithubRepo } else { "<none>" }) + ") ===") -ForegroundColor Cyan
        if (-not $GhExe) {
            Write-Host "gh CLI not installed." -ForegroundColor Yellow
        } elseif (-not $ResolvedGithubRepo) {
            Write-Host "No GitHub repo slug detected from git remotes (pass -GithubRepo or add a github remote)." -ForegroundColor Yellow
        } elseif (-not (Test-GhLoggedIn -GhExe $GhExe)) {
            Write-Host "gh CLI is NOT logged in yet. Run once in terminal: gh auth login" -ForegroundColor Yellow
        } else {
            & $GhExe issue list --repo $ResolvedGithubRepo --label $ResolvedLabel --state open --limit 15
        }
    }

    "ensure-label" {
        if (-not $ResolvedGithubRepo) { throw "Cannot resolve GitHub repo slug. Pass -GithubRepo or add a github remote." }
        if (-not (Test-GhLoggedIn -GhExe $GhExe)) {
            throw "gh CLI is not logged in. Run 'gh auth login' first."
        }
        & $GhExe label create $ResolvedLabel --repo $ResolvedGithubRepo --color "0E8A16" --description "Tasks dispatched from local Verifier to remote Orca" --force
        if ($LASTEXITCODE -ne 0) { throw "Failed to create/update label '$ResolvedLabel'." }
        Write-Host ("[OK] Label '" + $ResolvedLabel + "' is ready on " + $ResolvedGithubRepo) -ForegroundColor Green
    }

    "dispatch" {
        if ([string]::IsNullOrWhiteSpace($Title)) {
            throw "dispatch requires -Title."
        }
        $issueBody = $Body
        if ($BodyFile) {
            if (-not (Test-Path $BodyFile)) { throw "BodyFile not found: $BodyFile" }
            $issueBody = Get-Content -Path $BodyFile -Raw -Encoding UTF8
        }
        if ([string]::IsNullOrWhiteSpace($issueBody)) {
            throw "dispatch requires -Body or -BodyFile."
        }

        Assert-SanitizedText -Text $Title -FieldName "Title" -ExtraPatterns $ExtraPatterns
        Assert-SanitizedText -Text $issueBody -FieldName "Body" -ExtraPatterns $ExtraPatterns

        $wtName = if ($Name) { $Name } else { "fix-" + (Make-Slug -Raw $Title) }
        $issueNum = if ($IssueNumber) { $IssueNumber } else { $null }
        $issueUrl = if ($IssueNumber -and $ResolvedGithubRepo) { "https://github.com/$ResolvedGithubRepo/issues/$IssueNumber" } else { "" }
        if ($issueNum -and -not $Name) { $wtName = "fix-issue-$issueNum-" + (Make-Slug -Raw $Title) }

        if (-not $NoIssue -and -not $issueNum) {
            if (-not $ResolvedGithubRepo) {
                throw "No GitHub repo slug detected for Issue creation. Pass -GithubRepo, configure a github remote, or pass -NoIssue."
            }
            if (-not (Test-GhLoggedIn -GhExe $GhExe)) {
                throw "gh CLI is not logged in. Run 'gh auth login' once for GitHub Issues, OR pass -NoIssue to dispatch directly to Orca worktree."
            }
            if ($DryRun) {
                Write-Host "[DRY-RUN] Would ensure label '$ResolvedLabel' and create GitHub Issue on ${ResolvedGithubRepo}:" -ForegroundColor Cyan
                Write-Host ("  Title: " + $Title)
                Write-Host ("  Body length: " + $issueBody.Length + " chars (sanitization passed)")
            } else {
                & $GhExe label create $ResolvedLabel --repo $ResolvedGithubRepo --color "0E8A16" --description "Tasks dispatched from local Verifier to remote Orca" --force | Out-Null
                $tmpBody = [System.IO.Path]::GetTempFileName()
                try {
                    [System.IO.File]::WriteAllText($tmpBody, $issueBody, (New-Object System.Text.UTF8Encoding($false)))
                    $issueUrl = (& $GhExe issue create --repo $ResolvedGithubRepo --title $Title --body-file $tmpBody --label $ResolvedLabel).Trim()
                    if ($LASTEXITCODE -ne 0) { throw "gh issue create failed." }
                } finally {
                    Remove-Item -Force $tmpBody -ErrorAction SilentlyContinue
                }
                if ($issueUrl -match '/issues/(\d+)$') {
                    $issueNum = $Matches[1]
                    if (-not $Name) { $wtName = "fix-issue-$issueNum-" + (Make-Slug -Raw $Title) }
                }
                Write-Host ("[OK] Created GitHub Issue #" + $issueNum + ": " + $issueUrl) -ForegroundColor Green
            }
        }

        if ($IssueOnly) {
            Write-Host "[DONE] -IssueOnly set; skipped Orca worktree launch." -ForegroundColor Green
            return
        }

        Assert-OrcaReady
        if (-not $ResolvedOrcaRepo) {
            throw ("Could not auto-match a remote Orca repo on environment '$ResolvedOrcaEnv'. Available: " + ($RepoInfo.All -join ", ") + ". Pass -OrcaRepo name:<RepoName> or set 'orca_repo' in $ProjectCfgPath.")
        }

        $promptLines = @(
            ("请先执行 git fetch origin " + $ResolvedBaseBranch + " 并确保基于最新 origin/" + $ResolvedBaseBranch + " 开展工作。"),
            "开工前若项目根目录或对应子目录存在 AGENTS.md 及项目内交付技能文档，请先阅读并严格遵守其中的架构与防踩坑规范。",
            ""
        )
        if ($issueNum) {
            $promptLines += ("目标任务：修复 Issue #" + $issueNum + $(if ($issueUrl) { "（" + $issueUrl + "）" } else { "" }) + " —— " + $Title)
        } else {
            $promptLines += ("目标任务：" + $Title)
        }
        $remoteTestReq = if ($VerifyRemoteTestCmd) {
            "1. 补齐或更新对应单元测试，并在远程环境跑通离线检查命令：" + $VerifyRemoteTestCmd + "。"
        } else {
            "1. 补齐或更新对应单元测试，并在远程环境跑通不依赖本地内网环境的全部静态与离线单测检查。"
        }
        $promptLines += @(
            "",
            "--- 本地实测问题描述与验收标准（已脱敏） ---",
            $issueBody,
            "---",
            "",
            "完成要求：",
            $remoteTestReq,
            ("2. 完成后只将修复提交并推送到当前特性分支（origin/<你的分支名>），不要提前合入 origin/" + $ResolvedBaseBranch + "，也不要提前关闭 Issue（若项目使用 docs/milestones/ 追踪进度，目标最高标为 [~]）；等待本地 Verifier 拉取特性分支做真实环境复测并回发「验收通过」指令后，再由你合入 origin/" + $ResolvedBaseBranch + " 并关闭对应 Issue。"),
            "3. 最后用清晰自然语言输出 4 点交付摘要（改动文件清单、功能与逻辑概述、验证证据、特性分支名与本地真机复测重点）。"
        )
        $fullPrompt = $promptLines -join "`n"

        $orcaArgs = @(
            "worktree", "create",
            "--environment", $ResolvedOrcaEnv,
            "--repo", $ResolvedOrcaRepo,
            "--base-branch", $ResolvedBaseBranch,
            "--name", $wtName,
            "--agent", $ResolvedAgent,
            "--prompt", $fullPrompt,
            "--no-parent",
            "--json"
        )
        if ($issueNum) { $orcaArgs += @("--issue", $issueNum) }
        if ($Model)    { $orcaArgs += @("--model", $Model) }
        if ($Effort)   { $orcaArgs += @("--effort", $Effort) }

        if ($DryRun) {
            Write-Host "[DRY-RUN] Would launch Orca worktree on environment '$ResolvedOrcaEnv':" -ForegroundColor Cyan
            Write-Host ("  Repo      : " + $ResolvedOrcaRepo)
            Write-Host ("  BaseBranch: " + $ResolvedBaseBranch)
            Write-Host ("  Worktree  : " + $wtName)
            Write-Host ("  Agent     : " + $ResolvedAgent)
            Write-Host ("  Prompt    : " + $fullPrompt.Length + " chars (sanitization passed)")
            return
        }

        Write-Host ("[orca] Launching worktree '" + $wtName + "' on '" + $ResolvedOrcaEnv + "' (" + $ResolvedOrcaRepo + ", base=" + $ResolvedBaseBranch + ") with agent '" + $ResolvedAgent + "' ...") -ForegroundColor Cyan
        $res = Invoke-NativeSafe -ExePath $OrcaExe -ArgList $orcaArgs -RepoRoot $RepoRoot
        $res.Output | ForEach-Object { Write-Host $_ }
        if ($res.ExitCode -ne 0) { throw "orca worktree create failed (exit $($res.ExitCode))." }
    }

    "read" {
        Assert-OrcaReady
        if (-not $Session) { throw "read requires -Session (e.g. orca_session_id:...)." }
        & $OrcaExe agent read --environment $ResolvedOrcaEnv $Session --limit $Limit
    }

    "reply" {
        Assert-OrcaReady
        if (-not $Session) { throw "reply requires -Session (e.g. orca_session_id:...)." }
        $replyText = $Message
        if ($MessageFile) {
            if (-not (Test-Path $MessageFile)) { throw "MessageFile not found: $MessageFile" }
            $replyText = Get-Content -Path $MessageFile -Raw -Encoding UTF8
        }
        if ([string]::IsNullOrWhiteSpace($replyText)) { throw "reply requires -Message or -MessageFile." }
        Assert-SanitizedText -Text $replyText -FieldName "Message" -ExtraPatterns $ExtraPatterns
        $sendArgs = @("agent", "send", "--environment", $ResolvedOrcaEnv, $Session, $replyText, "--json")
        if ($Now) { $sendArgs += "--now" }
        if ($DryRun) {
            Write-Host ("[DRY-RUN] Would send sanitized reply (" + $replyText.Length + " chars) to " + $Session + " on env '" + $ResolvedOrcaEnv + "'") -ForegroundColor Cyan
            return
        }
        $res = Invoke-NativeSafe -ExePath $OrcaExe -ArgList $sendArgs -RepoRoot $RepoRoot
        $res.Output | ForEach-Object { Write-Host $_ }
        if ($res.ExitCode -ne 0) { throw "orca agent send failed (exit $($res.ExitCode))." }
    }

    "approve" {
        Assert-OrcaReady
        if (-not $Session) { throw "approve requires -Session (e.g. orca_session_id:...)." }
        $rawExtra = $Message
        if ($MessageFile) {
            if (-not (Test-Path $MessageFile)) { throw "MessageFile not found: $MessageFile" }
            $rawExtra = Get-Content -Path $MessageFile -Raw -Encoding UTF8
        }
        $extra = if ([string]::IsNullOrWhiteSpace($rawExtra)) { "本地单测与真机实测全部通过。" } else { $rawExtra }
        Assert-SanitizedText -Text $extra -FieldName "Message" -ExtraPatterns $ExtraPatterns
        $issuePart = if ($IssueNumber) { "并关闭 Issue #$IssueNumber（若远程环境未登录 gh 请在回复中说明，本地代为关闭）" } else { "并关闭对应 Issue（若远程环境未登录 gh 请在回复中说明）" }
        $approveLines = @(
            "【本地 Verifier 验收通过】",
            $extra,
            "",
            "请完成收尾操作：",
            ("1. 若项目使用 docs/milestones/ 与 docs/ROADMAP.md 追踪进度且本次涉及已标 [~] 的目标，可按验收结论勾选为 [x] 并同步刷新计数（文档中禁止出现代码托管平台名称）；随后将当前特性分支干净合入（fast-forward 或 rebase 后合并）到最新 origin/" + $ResolvedBaseBranch + " 并推送 origin " + $ResolvedBaseBranch + "；"),
            ("2. " + $issuePart + "；"),
            ("3. 如远端特性分支已合入且不再需要，清理远端特性分支，最后简短回复最终 " + $ResolvedBaseBranch + " commit SHA 与关闭结果。")
        )
        $approveMsg = $approveLines -join "`n"
        $sendArgs = @("agent", "send", "--environment", $ResolvedOrcaEnv, $Session, $approveMsg, "--json")
        if ($Now) { $sendArgs += "--now" }
        if ($DryRun) {
            Write-Host ("[DRY-RUN] Would send approval message (" + $approveMsg.Length + " chars) to " + $Session + " on env '" + $ResolvedOrcaEnv + "'") -ForegroundColor Cyan
            Write-Host $approveMsg
            return
        }
        $res = Invoke-NativeSafe -ExePath $OrcaExe -ArgList $sendArgs -RepoRoot $RepoRoot
        $res.Output | ForEach-Object { Write-Host $_ }
        if ($res.ExitCode -ne 0) { throw "orca agent send (approve) failed (exit $($res.ExitCode))." }
    }
}
