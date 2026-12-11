<#
.SYNOPSIS
    Gemini2Orca: Zero-config sanitized bidirectional dual-remote Git sync tool.
    Automatically detects current local branch and mirror remote (inherits local Git credentials),
    and supports safe unmerged feature-branch previews without moving sync anchors.
    Compatible with Windows PowerShell 5.1.

.EXAMPLE
    sync_mirror.cmd status
    sync_mirror.cmd pull                         # dry-run preview from <mirror>/<branch>
    sync_mirror.cmd pull -Apply                  # apply incremental delta onto local branch
    sync_mirror.cmd pull -Branch fix-xxx -Apply  # preview/apply unmerged Orca feature branch (anchor untouched)
    sync_mirror.cmd mark-synced                  # record sync anchors after committing local branch
    sync_mirror.cmd push                         # dry-run preview from local branch -> <mirror>/<branch>
    sync_mirror.cmd push -Execute -Message "sync: update"
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("status", "pull", "push", "mark-synced")]
    [string]$Action = "status",

    [string]$RepoPath = "",
    [switch]$Apply,
    [switch]$Execute,
    [switch]$ForceDirty,
    [string]$Branch = "",
    [string]$Message = "",
    [string]$GithubRemote = "",
    [string]$GithubBranch = "",
    [string]$MirrorBranch = "",
    [string]$GitlabBranch = ""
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
        return $null
    }
}

$StartDir = if ([string]::IsNullOrWhiteSpace($RepoPath)) { (Get-Location).Path } else { (Resolve-Path $RepoPath).Path }
$RepoRoot = ((& git -C $StartDir rev-parse --show-toplevel 2>$null) | Out-String).Trim()
if (-not $RepoRoot) {
    throw "Directory '$StartDir' is not inside a git repository."
}
$RepoRoot = $RepoRoot -replace '/', '\'
$GitDir = Join-Path $RepoRoot ".git"
$StateFile = Join-Path $GitDir "github-sync-state.json"
$WorktreeDir = Join-Path $GitDir "gh-sync-worktree"

$GlobalCfg = Read-OptionalJson -Path (Join-Path $env:USERPROFILE ".gemini\config\gemini2orca.local.json")
$ProjectCfg = Read-OptionalJson -Path (Join-Path $GitDir "gemini2orca.local.json")

# Paths strictly forbidden from EVER being pushed to external mirror
$PushBlockedPatterns = @(
    '^\.env$',
    '^\.env\.(?!example$)',
    '^backend/wheels/',
    '^data/secrets/',
    '(^|/)secrets?/',
    '\.whl$',
    '\.pem$',
    '\.key$'
)

# Paths skipped when pulling from mirror into local working branch
$PullSkippedPatterns = @(
    '^\.env$',
    '^\.env\.(?!example$)',
    '^backend/wheels/',
    '^data/secrets/',
    '(^|/)secrets?/',
    '^\.stitch/',
    '\.whl$',
    '\.pem$',
    '\.key$'
)

foreach ($cfg in @($GlobalCfg, $ProjectCfg)) {
    $extraBlocked = Get-JsonProp $cfg "extra_blocked_paths"
    if ($null -ne $extraBlocked) {
        foreach ($pat in @($extraBlocked)) {
            $s = [string]$pat
            if (-not [string]::IsNullOrWhiteSpace($s)) {
                $PushBlockedPatterns += $s
                $PullSkippedPatterns += $s
            }
        }
    }
}

function Test-MatchesAny {
    param([string]$Path, [string[]]$Patterns)
    foreach ($pat in $Patterns) {
        if ($Path -match $pat) { return $true }
    }
    return $false
}

function Resolve-PythonExe {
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
    throw "Python executable not found in repo .venv or PATH."
}

function Invoke-Git {
    param([string[]]$ArgsList, [string]$WorkingDir = $RepoRoot, [switch]$AllowFail)
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & git -C $WorkingDir -c core.quotepath=false @ArgsList 2>&1
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if (-not $AllowFail -and $code -ne 0) {
        $text = ($out | Out-String).Trim()
        throw "git $($ArgsList -join ' ') failed (exit $code): $text"
    }
    return [PSCustomObject]@{
        ExitCode = $code
        Output   = @($out | ForEach-Object { $_.ToString() })
    }
}

function Get-CurrentBranch {
    return ((Invoke-Git @("rev-parse", "--abbrev-ref", "HEAD")).Output -join "").Trim()
}

function Detect-MirrorRemote {
    $res = Invoke-Git @("remote", "-v") -AllowFail
    $remotes = [ordered]@{}
    foreach ($line in $res.Output) {
        if ($line -match '^(\S+)\s+(\S+)\s+\(fetch\)$') {
            $remotes[$Matches[1]] = $Matches[2]
        }
    }
    if ($remotes.Contains("github")) { return "github" }
    foreach ($k in $remotes.Keys) {
        if ([string]$remotes[$k] -match 'github\.com') { return $k }
    }
    return "github"
}

function Pick-First {
    param([string[]]$Values)
    foreach ($v in $Values) {
        if (-not [string]::IsNullOrWhiteSpace($v)) { return $v.Trim() }
    }
    return ""
}

$CurrentBranch = Get-CurrentBranch
$DetectedRemote = Detect-MirrorRemote

function Read-SyncState {
    $existing = Read-OptionalJson -Path $StateFile
    $rem = Pick-First @(
        $GithubRemote,
        [string](Get-JsonProp $ProjectCfg "github_remote"),
        [string](Get-JsonProp $GlobalCfg "github_remote"),
        [string](Get-JsonProp $existing "github_remote"),
        $DetectedRemote
    )
    $localBr = Pick-First @(
        $GitlabBranch,
        [string](Get-JsonProp $ProjectCfg "base_branch"),
        [string](Get-JsonProp $GlobalCfg "base_branch"),
        [string](Get-JsonProp $existing "gitlab_branch"),
        $CurrentBranch
    )
    $remoteBr = Pick-First @(
        $GithubBranch,
        [string](Get-JsonProp $ProjectCfg "github_branch"),
        [string](Get-JsonProp $GlobalCfg "github_branch"),
        [string](Get-JsonProp $existing "github_branch"),
        $localBr
    )
    $mirBr = Pick-First @(
        $MirrorBranch,
        [string](Get-JsonProp $ProjectCfg "mirror_branch"),
        [string](Get-JsonProp $GlobalCfg "mirror_branch"),
        [string](Get-JsonProp $existing "mirror_branch"),
        ("gh-" + $remoteBr)
    )
    return [ordered]@{
        github_remote      = $rem
        github_branch      = $remoteBr
        mirror_branch      = $mirBr
        gitlab_branch      = $localBr
        last_github_commit = [string](Get-JsonProp $existing "last_github_commit")
        last_gitlab_commit = [string](Get-JsonProp $existing "last_gitlab_commit")
        updated_at         = [string](Get-JsonProp $existing "updated_at")
    }
}

function Write-SyncState {
    param([hashtable]$State)
    $State.updated_at = (Get-Date).ToString("yyyy-MM-ddTHH:mm:ssK")
    $json = $State | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText($StateFile, $json + "`n", (New-Object System.Text.UTF8Encoding($false)))
}

function Assert-DualRemoteConfigured {
    param([hashtable]$State)
    if ($State.github_remote -eq "origin") {
        throw "Detected single-remote GitHub mode (mirror remote == 'origin'). sync_mirror is only needed for dual-remote sanitized sync (internal 'origin' + separate mirror remote). For a single GitHub repo, use standard 'git fetch origin <branch>' / 'git pull' directly."
    }
}

function Assert-OnGitlabBranch {
    param([string]$Expected)
    $cur = Get-CurrentBranch
    if ($cur -ne $Expected) {
        throw ("Current branch is '$cur', but the recorded sync anchor is on '$Expected'. Switch back with 'git checkout $Expected', OR re-anchor on '$cur' with 'sync_mirror.cmd mark-synced -GitlabBranch $cur -GithubBranch $cur' (or pass -GitlabBranch $cur -GithubBranch $cur).")
    }
}

function Ensure-GithubFetched {
    param([hashtable]$State)
    $rem = $State.github_remote
    $br  = $State.github_branch
    $mir = $State.mirror_branch
    Write-Host "[sync] Fetching $rem/$br ..." -ForegroundColor Cyan
    [void](Invoke-Git @("fetch", $rem))
    $remoteTip = ((Invoke-Git @("rev-parse", "$rem/$br")).Output -join "").Trim()
    $mirCheck = Invoke-Git @("rev-parse", "--verify", "refs/heads/$mir") -AllowFail
    if ($mirCheck.ExitCode -ne 0) {
        [void](Invoke-Git @("branch", $mir, "$rem/$br"))
        [void](Invoke-Git @("branch", "--set-upstream-to=$rem/$br", $mir))
    } else {
        $isAnc = Invoke-Git @("merge-base", "--is-ancestor", $mir, "$rem/$br") -AllowFail
        if ($isAnc.ExitCode -eq 0) {
            [void](Invoke-Git @("branch", "-f", $mir, "$rem/$br"))
        }
    }
    return $remoteTip
}

function Get-DeltaEntries {
    param([string]$FromRef, [string]$ToRef)
    $res = Invoke-Git @("diff", "--name-status", "--no-renames", $FromRef, $ToRef)
    $entries = @()
    foreach ($line in $res.Output) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $parts = $line -split "`t", 2
        if ($parts.Count -lt 2) { continue }
        $entries += [PSCustomObject]@{
            Status = $parts[0].Trim()
            Path   = $parts[1].Trim()
        }
    }
    return $entries
}

function Show-Status {
    $state = Read-SyncState
    Assert-DualRemoteConfigured -State $state
    $ghTip = Ensure-GithubFetched -State $state
    $head  = ((Invoke-Git @("rev-parse", "HEAD")).Output -join "").Trim()
    $curBr = Get-CurrentBranch
    $dirty = (Invoke-Git @("status", "--porcelain")).Output

    Write-Host ""
    Write-Host "=== Gemini2Orca Dual-Remote Sync Status ===" -ForegroundColor Green
    Write-Host "Repository          : $RepoRoot"
    Write-Host "Current branch      : $curBr (HEAD: $($head.Substring(0,7)))"
    if ($curBr -ne $state.gitlab_branch) {
        Write-Host ("[NOTE] Recorded sync branch is '$($state.gitlab_branch)', while HEAD is on '$curBr'. Switch back to '$($state.gitlab_branch)' or run 'sync_mirror.cmd mark-synced -GitlabBranch $curBr -GithubBranch $curBr' to re-anchor.") -ForegroundColor Yellow
    }
    Write-Host "Working tree dirty  : $($dirty.Count) item(s)"
    Write-Host "Mirror remote tip   : $($state.github_remote)/$($state.github_branch) -> $($ghTip.Substring(0,7))"
    Write-Host "Last synced mirror  : $(if ($state.last_github_commit) { $state.last_github_commit.Substring(0,7) } else { '<not set>' })"
    Write-Host "Last synced local   : $(if ($state.last_gitlab_commit) { $state.last_gitlab_commit.Substring(0,7) } else { '<not set>' })"

    if ($state.last_github_commit -and $state.last_github_commit -ne $ghTip) {
        $ghLogs = (Invoke-Git @("log", "--oneline", "$($state.last_github_commit)..$ghTip")).Output
        Write-Host ""
        Write-Host "[PULL AVAILABLE] $($ghLogs.Count) new commit(s) on $($state.github_remote)/$($state.github_branch):" -ForegroundColor Yellow
        $ghLogs | ForEach-Object { Write-Host "  $_" }
        $entries = @(Get-DeltaEntries -FromRef $state.last_github_commit -ToRef $ghTip)
        $alembic = @($entries | Where-Object { $_.Path -like "backend/alembic/versions/*" })
        $routers = @($entries | Where-Object { $_.Path -like "*router*.py" })
        Write-Host "  Files changed: $($entries.Count) | Alembic migrations: $($alembic.Count) | Routers: $($routers.Count)"
    } else {
        Write-Host ""
        Write-Host "[PULL] Local $curBr is up-to-date with $($state.github_remote)/$($state.github_branch)." -ForegroundColor Green
    }

    if ($state.last_gitlab_commit -and $state.last_gitlab_commit -ne $head) {
        $glLogs = (Invoke-Git @("log", "--oneline", "$($state.last_gitlab_commit)..$head")).Output
        Write-Host ""
        Write-Host "[PUSH AVAILABLE] $($glLogs.Count) new commit(s) on local $curBr to push to mirror:" -ForegroundColor Cyan
        $glLogs | ForEach-Object { Write-Host "  $_" }
    } elseif (-not $state.last_gitlab_commit) {
        Write-Host ""
        Write-Host "[NOTE] Sync anchors not initialized yet. Commit your current state on '$($state.gitlab_branch)' and run: sync_mirror.cmd mark-synced" -ForegroundColor Yellow
    } else {
        Write-Host ""
        Write-Host "[PUSH] Mirror remote is up-to-date with local $curBr." -ForegroundColor Green
    }
}

function Invoke-PullFromGithub {
    $state = Read-SyncState
    Assert-DualRemoteConfigured -State $state
    Assert-OnGitlabBranch -Expected $state.gitlab_branch
    $ghTip = Ensure-GithubFetched -State $state

    $isFeaturePull = -not [string]::IsNullOrWhiteSpace($Branch)
    if ($isFeaturePull) {
        Write-Host "[sync] Fetching $($state.github_remote)/$Branch for local verification ..." -ForegroundColor Cyan
        $null = Invoke-Git @("fetch", $state.github_remote, $Branch)
        $targetTip = ((Invoke-Git @("rev-parse", "FETCH_HEAD")).Output -join "").Trim()
        $baseRef = ((Invoke-Git @("merge-base", $ghTip, $targetTip)).Output -join "").Trim()
        if (-not $baseRef -and $state.last_github_commit) { $baseRef = $state.last_github_commit }
        if (-not $baseRef) { throw "Cannot determine merge-base between '$($state.github_remote)/$($state.github_branch)' and '$Branch'." }
        if ($baseRef -eq $targetTip) {
            Write-Host "[pull] Feature branch '$Branch' has no commits ahead of $($state.github_remote)/$($state.github_branch) ($($targetTip.Substring(0,7)))." -ForegroundColor Green
            return
        }
    } else {
        if (-not $state.last_github_commit) {
            throw "last_github_commit is not set in $StateFile. Run 'sync_mirror.cmd mark-synced' after initial alignment."
        }
        $baseRef = $state.last_github_commit
        $targetTip = $ghTip
        if ($baseRef -eq $targetTip) {
            Write-Host "[pull] Nothing new on $($state.github_remote)/$($state.github_branch) ($($targetTip.Substring(0,7)))." -ForegroundColor Green
            return
        }
    }

    $logs = (Invoke-Git @("log", "--oneline", "$baseRef..$targetTip")).Output
    $allEntries = @(Get-DeltaEntries -FromRef $baseRef -ToRef $targetTip)
    $included = @($allEntries | Where-Object { -not (Test-MatchesAny -Path $_.Path -Patterns $PullSkippedPatterns) })
    $skipped  = @($allEntries | Where-Object { Test-MatchesAny -Path $_.Path -Patterns $PullSkippedPatterns })

    Write-Host ""
    $label = if ($isFeaturePull) { "Feature Branch Verification Preview ($Branch)" } else { "Pull Preview" }
    Write-Host "=== ${label}: $($baseRef.Substring(0,7))..$($targetTip.Substring(0,7)) ===" -ForegroundColor Cyan
    Write-Host "Commits ($($logs.Count)):"
    $logs | ForEach-Object { Write-Host "  $_" }
    Write-Host "Files to apply: $($included.Count) | Skipped protected paths: $($skipped.Count)"
    $alembic = @($included | Where-Object { $_.Path -like "backend/alembic/versions/*" })
    $prompts = @($included | Where-Object { $_.Path -like "*llms/prompts/*" })
    $routers = @($included | Where-Object { $_.Path -like "*router*.py" })
    if ($alembic.Count -gt 0) {
        Write-Host "[DB WARNING] Alembic migrations changed ($($alembic.Count)):" -ForegroundColor Yellow
        $alembic | ForEach-Object { Write-Host "  $($_.Status) $($_.Path)" }
    }
    if ($prompts.Count -gt 0) {
        Write-Host "[PROMPT NOTE] Prompt files changed ($($prompts.Count)) - verify manifest SHA256 after apply." -ForegroundColor Yellow
    }
    if ($routers.Count -gt 0) {
        Write-Host "[AUTH NOTE] Router files changed ($($routers.Count)) - verify auth coverage:" -ForegroundColor Yellow
        $routers | ForEach-Object { Write-Host "  $($_.Status) $($_.Path)" }
    }
    if ($skipped.Count -gt 0) {
        Write-Host "Skipped protected paths:" -ForegroundColor DarkGray
        $skipped | ForEach-Object { Write-Host "  [SKIP] $($_.Path)" }
    }

    if (-not $Apply) {
        Write-Host ""
        Write-Host "Dry-run complete. Re-run with '-Apply' to apply these changes onto '$($state.gitlab_branch)'." -ForegroundColor Green
        return
    }

    $dirty = (Invoke-Git @("status", "--porcelain")).Output
    if ($dirty.Count -gt 0 -and -not $ForceDirty) {
        throw "Working tree on '$($state.gitlab_branch)' is not clean ($($dirty.Count) changes). Commit/stash first or pass -ForceDirty."
    }

    if ($included.Count -eq 0) {
        if ($isFeaturePull) {
            Write-Host "[pull] Feature branch '$Branch' only touched skipped paths." -ForegroundColor Green
            return
        }
        Write-Host "[pull] Only skipped paths changed. Updating last_github_commit anchor." -ForegroundColor Green
        $state.last_github_commit = $targetTip
        Write-SyncState -State $state
        return
    }

    $patchFile = Join-Path $GitDir "gh-pull-delta.patch"
    $pyFile    = Join-Path $GitDir "gh-pull-helper.py"
    $pathsFile = Join-Path $GitDir "gh-pull-paths.txt"
    try {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        $pathsText = (@($included | ForEach-Object { "$($_.Status)`t$($_.Path)" }) -join "`n")
        [System.IO.File]::WriteAllText($pathsFile, $pathsText, $utf8NoBom)

        $py = Resolve-PythonExe
        $pyScript = @'
import subprocess, sys
from pathlib import Path

repo, base_ref, tip_ref, paths_file, out_patch = sys.argv[1:6]
raw_lines = Path(paths_file).read_text(encoding="utf-8").splitlines()
items = [line.split("\t", 1) for line in raw_lines if "\t" in line]

def git_out(*args: str, check: bool = True) -> bytes:
    proc = subprocess.run(
        ["git", "-C", repo, "-c", "core.quotepath=false", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", errors="replace"))
    return proc.stdout if proc.returncode == 0 else b""

def blob_oid(ref: str, path: str) -> str:
    out = git_out("rev-parse", "--verify", "-q", f"{ref}:{path}", check=False)
    return out.decode("utf-8").strip()

normal_paths = []
forward_from_head = []
skipped_identical = []

for status, path in items:
    if status.startswith("A"):
        head_oid = blob_oid("HEAD", path)
        if head_oid:
            tip_oid = blob_oid(tip_ref, path)
            if head_oid == tip_oid:
                skipped_identical.append(path)
                continue
            hist = git_out("log", "--format=%H", f"{base_ref}..{tip_ref}", "--", path, check=False).decode("utf-8").splitlines()
            if any(blob_oid(c, path) == head_oid for c in hist):
                forward_from_head.append(path)
                continue
    normal_paths.append(path)

chunks = []
for i in range(0, len(normal_paths), 50):
    batch = normal_paths[i:i+50]
    raw = git_out("diff", "--binary", base_ref, tip_ref, "--", *batch)
    if raw:
        chunks.append(raw)

for path in forward_from_head:
    raw = git_out("diff", "--binary", "HEAD", tip_ref, "--", path)
    if raw:
        chunks.append(raw)

Path(out_patch).write_bytes(b"".join(chunks))
if skipped_identical:
    print(f"[pull] Skipped {len(skipped_identical)} already-identical file(s): {', '.join(skipped_identical)}")
if forward_from_head:
    print(f"[pull] Fast-forwarded {len(forward_from_head)} shared file(s) from HEAD: {', '.join(forward_from_head)}")
'@
        [System.IO.File]::WriteAllText($pyFile, $pyScript, $utf8NoBom)
        & $py $pyFile $RepoRoot $baseRef $targetTip $pathsFile $patchFile
        if ($LASTEXITCODE -ne 0) { throw "Failed to build incremental patch." }

        $applyRes = Invoke-Git @("apply", "--3way", "--whitespace=nowarn", $patchFile) -AllowFail
        if ($applyRes.ExitCode -ne 0) {
            Write-Host ""
            Write-Host "[CONFLICT] git apply --3way reported conflicts:" -ForegroundColor Yellow
            $applyRes.Output | ForEach-Object { Write-Host "  $_" }
            Write-Host ""
            Write-Host "Resolve the conflicts, verify tests, commit on '$($state.gitlab_branch)', then run: sync_mirror.cmd mark-synced" -ForegroundColor Yellow
            return
        }
    } finally {
        if (Test-Path $patchFile) { Remove-Item -Force $patchFile -ErrorAction SilentlyContinue }
        if (Test-Path $pyFile)    { Remove-Item -Force $pyFile -ErrorAction SilentlyContinue }
        if (Test-Path $pathsFile) { Remove-Item -Force $pathsFile -ErrorAction SilentlyContinue }
    }

    Write-Host ""
    if ($isFeaturePull) {
        Write-Host "[OK] Applied $($included.Count) file(s) from feature branch '$Branch' onto working tree (sync anchor UNTOUCHED)!" -ForegroundColor Green
        Write-Host "Next steps (Feature-Branch Verification Gate):"
        Write-Host "  1. Run local tests & live verification."
        Write-Host "  2. If FAIL: discard local preview and send feedback via orca_handoff.cmd reply."
        Write-Host "  3. If PASS: run orca_handoff.cmd approve so Orca merges '$Branch' -> $($state.github_remote)/$($state.github_branch) & closes Issue, then clean working tree and run sync_mirror.cmd pull -Apply."
    } else {
        Write-Host "[OK] Applied $($included.Count) file(s) cleanly onto '$($state.gitlab_branch)'!" -ForegroundColor Green
        Write-Host "Next steps:"
        Write-Host "  1. Review 'git status' and run local tests."
        Write-Host "  2. Commit to '$($state.gitlab_branch)' (and push to 'origin' when ready)."
        Write-Host "  3. Run 'sync_mirror.cmd mark-synced' to record the new sync anchor."
    }
}

function Invoke-PushToGithub {
    $state = Read-SyncState
    Assert-DualRemoteConfigured -State $state
    Assert-OnGitlabBranch -Expected $state.gitlab_branch
    $ghTip = Ensure-GithubFetched -State $state
    $head  = ((Invoke-Git @("rev-parse", "HEAD")).Output -join "").Trim()

    if (-not $state.last_gitlab_commit) {
        throw "last_gitlab_commit is not set. Commit your current state and run 'sync_mirror.cmd mark-synced' first."
    }
    if ($state.last_github_commit -and $state.last_github_commit -ne $ghTip) {
        throw "Mirror $($state.github_remote)/$($state.github_branch) has un-pulled commits ($($state.last_github_commit.Substring(0,7))..$($ghTip.Substring(0,7))). Run 'sync_mirror.cmd pull' first so remote Orca work is never overwritten."
    }
    if ($state.last_gitlab_commit -eq $head) {
        Write-Host "[push] Local '$($state.gitlab_branch)' has no new commits since last sync ($($head.Substring(0,7)))." -ForegroundColor Green
        return
    }

    $dirty = (Invoke-Git @("status", "--porcelain")).Output
    if ($dirty.Count -gt 0 -and -not $ForceDirty) {
        throw "Working tree on '$($state.gitlab_branch)' has uncommitted changes ($($dirty.Count)). Commit them first before pushing to mirror."
    }

    $logs = (Invoke-Git @("log", "--oneline", "$($state.last_gitlab_commit)..$head")).Output
    $allEntries = @(Get-DeltaEntries -FromRef $state.last_gitlab_commit -ToRef $head)
    $allowed = @($allEntries | Where-Object { -not (Test-MatchesAny -Path $_.Path -Patterns $PushBlockedPatterns) })
    $blocked = @($allEntries | Where-Object { Test-MatchesAny -Path $_.Path -Patterns $PushBlockedPatterns })

    Write-Host ""
    Write-Host "=== Sanitized Push Preview: $($state.gitlab_branch) ($($state.last_gitlab_commit.Substring(0,7))..$($head.Substring(0,7))) -> $($state.github_remote)/$($state.github_branch) ===" -ForegroundColor Cyan
    Write-Host "Source commits ($($logs.Count)):"
    $logs | ForEach-Object { Write-Host "  $_" }
    Write-Host "Files to sync to mirror : $($allowed.Count)"
    $allowed | Select-Object -First 40 | ForEach-Object { Write-Host "  $($_.Status)`t$($_.Path)" }
    if ($allowed.Count -gt 40) { Write-Host "  ... and $($allowed.Count - 40) more file(s)" }
    if ($blocked.Count -gt 0) {
        Write-Host "Blocked sensitive/internal paths (NEVER pushed to mirror):" -ForegroundColor Yellow
        $blocked | ForEach-Object { Write-Host "  [BLOCKED] $($_.Path)" }
    }

    if (-not $Execute) {
        Write-Host ""
        Write-Host "Dry-run complete. Re-run with '-Execute' to commit to '$($state.mirror_branch)' and push to '$($state.github_remote)/$($state.github_branch)'." -ForegroundColor Green
        return
    }

    if ($allowed.Count -eq 0) {
        Write-Host "[push] Only blocked/internal files changed. Updating last_gitlab_commit anchor without pushing." -ForegroundColor Green
        $state.last_gitlab_commit = $head
        Write-SyncState -State $state
        return
    }

    if (Test-Path $WorktreeDir) {
        [void](Invoke-Git @("worktree", "remove", "--force", $WorktreeDir) -AllowFail)
        if (Test-Path $WorktreeDir) { Remove-Item -Recurse -Force $WorktreeDir -ErrorAction SilentlyContinue }
    }

    $pyPushFile     = Join-Path $GitDir "gh-push-helper.py"
    $pathsPushFile  = Join-Path $GitDir "gh-push-paths.txt"
    $blockedPatFile = Join-Path $GitDir "gh-push-blocked.txt"
    try {
        [void](Invoke-Git @("worktree", "add", "--force", $WorktreeDir, $state.mirror_branch))

        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        $serialized = (@($allowed | ForEach-Object { "$($_.Status)`t$($_.Path)" }) -join "`n")
        [System.IO.File]::WriteAllText($pathsPushFile, $serialized, $utf8NoBom)
        [System.IO.File]::WriteAllText($blockedPatFile, ($PushBlockedPatterns -join "`n"), $utf8NoBom)

        $py = Resolve-PythonExe
        $pySync = @'
import re, subprocess, sys
from pathlib import Path

repo, wt, src_ref, items_file, blocked_file = sys.argv[1:6]
items = [line for line in Path(items_file).read_text(encoding="utf-8").splitlines() if "\t" in line]
blocked_pats = [
    re.compile(line)
    for line in Path(blocked_file).read_text(encoding="utf-8").splitlines()
    if line.strip()
]

def is_blocked(p: str) -> bool:
    return any(r.search(p) for r in blocked_pats)

for raw in items:
    status, path = raw.split("\t", 1)
    if is_blocked(path):
        continue
    dst = Path(wt) / path
    if status.startswith("D"):
        if dst.exists():
            subprocess.check_call(["git", "-C", wt, "rm", "-f", "--", path])
    else:
        blob = subprocess.check_output(["git", "-C", repo, "show", f"{src_ref}:{path}"])
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(blob)
        subprocess.check_call(["git", "-C", wt, "add", "--", path])

tracked = subprocess.check_output(["git", "-C", wt, "-c", "core.quotepath=false", "ls-files"], text=True, encoding="utf-8").splitlines()
leaks = [p for p in tracked if is_blocked(p)]
if leaks:
    raise SystemExit(f"SECURITY ABORT: blocked paths detected in mirror tree: {leaks}")
'@
        [System.IO.File]::WriteAllText($pyPushFile, $pySync, $utf8NoBom)
        & $py $pyPushFile $RepoRoot $WorktreeDir $head $pathsPushFile $blockedPatFile
        if ($LASTEXITCODE -ne 0) { throw "Sanitized sync into mirror worktree failed (exit $LASTEXITCODE)." }

        $staged = (Invoke-Git @("status", "--porcelain") -WorkingDir $WorktreeDir).Output
        if ($staged.Count -eq 0) {
            Write-Host "[push] Mirror branch already has identical file contents. Updating anchor." -ForegroundColor Green
            $state.last_gitlab_commit = $head
            Write-SyncState -State $state
            return
        }

        $commitMsg = if ($Message.Trim()) {
            $Message.Trim()
        } else {
            "sync: from $($state.gitlab_branch) ($($state.last_gitlab_commit.Substring(0,7))..$($head.Substring(0,7)))"
        }
        [void](Invoke-Git @("commit", "-m", $commitMsg) -WorkingDir $WorktreeDir)
        $newMirrorTip = ((Invoke-Git @("rev-parse", "HEAD") -WorkingDir $WorktreeDir).Output -join "").Trim()

        Write-Host "[push] Pushing $($state.mirror_branch) ($($newMirrorTip.Substring(0,7))) -> $($state.github_remote)/$($state.github_branch) ..." -ForegroundColor Cyan
        [void](Invoke-Git @("push", $state.github_remote, "$($state.mirror_branch):$($state.github_branch)") -WorkingDir $WorktreeDir)

        $state.last_github_commit = $newMirrorTip
        $state.last_gitlab_commit = $head
        Write-SyncState -State $state
        Write-Host "[OK] Pushed sanitized changes to $($state.github_remote)/$($state.github_branch) ($($newMirrorTip.Substring(0,7)))!" -ForegroundColor Green
    } finally {
        if (Test-Path $pyPushFile)     { Remove-Item -Force $pyPushFile -ErrorAction SilentlyContinue }
        if (Test-Path $pathsPushFile)  { Remove-Item -Force $pathsPushFile -ErrorAction SilentlyContinue }
        if (Test-Path $blockedPatFile) { Remove-Item -Force $blockedPatFile -ErrorAction SilentlyContinue }
        [void](Invoke-Git @("worktree", "remove", "--force", $WorktreeDir) -AllowFail)
        if (Test-Path $WorktreeDir) { Remove-Item -Recurse -Force $WorktreeDir -ErrorAction SilentlyContinue }
    }
}

function Invoke-MarkSynced {
    $state = Read-SyncState
    Assert-DualRemoteConfigured -State $state
    Assert-OnGitlabBranch -Expected $state.gitlab_branch
    $dirty = (Invoke-Git @("status", "--porcelain")).Output
    if ($dirty.Count -gt 0 -and -not $ForceDirty) {
        throw "Working tree on '$($state.gitlab_branch)' is not clean. Commit your changes first, then run mark-synced."
    }
    $ghTip = Ensure-GithubFetched -State $state
    $head  = ((Invoke-Git @("rev-parse", "HEAD")).Output -join "").Trim()
    $state.last_github_commit = $ghTip
    $state.last_gitlab_commit = $head
    Write-SyncState -State $state
    Write-Host "[OK] Updated sync anchors:" -ForegroundColor Green
    Write-Host "  last_github_commit = $ghTip"
    Write-Host "  last_gitlab_commit = $head"
}

switch ($Action) {
    "status"      { Show-Status }
    "pull"        { Invoke-PullFromGithub }
    "push"        { Invoke-PushToGithub }
    "mark-synced" { Invoke-MarkSynced }
}
