# scripts/sync-config.ps1
#
# Copy the repo's opencode/ config files to the global config directory.
# The global ~/.config/opencode is an independent copy (not a symlink), so the
# repo is the source of truth: edits must be synced here to take effect.
#
# Provider selection: the repo's opencode/ template is the DeepSeek official
# API configuration. -Provider rewrites the synced copy (never the repo) to
# one of the supported OpenCode providers. The local model key stays
# `deepseek-flash` (mapped through modelID to the provider's catalog model
# `deepseek-v4.1-flash`). The choice is saved in <Destination>/.sync-provider
# and reused by later runs that omit -Provider. After copying, the script
# reloads the running OpenCode service through opencode-cli.exe (falling back
# to a service restart).
#
# Usage:
#   .\scripts\sync-config.ps1                           # default/saved provider (deepseek on first run)
#   .\scripts\sync-config.ps1 -Provider deepseek        # DeepSeek official API (default)
#   .\scripts\sync-config.ps1 -Provider opencode-go     # OpenCode Go
#   .\scripts\sync-config.ps1 -Provider opencode        # OpenCode pay-as-you-go
#   .\scripts\sync-config.ps1 -Src "D:\path\to\opencode"
#   .\scripts\sync-config.ps1 -Destination "D:\path\to\config"  # override target dir (for testing)
#   .\scripts\sync-config.ps1 -NoReload                 # skip the post-sync opencode reload
#   .\scripts\sync-config.ps1 -WhatIf                   # preview the plan: no files written, no deletions performed, no reload

param(
    [string]$Src = "",
    [string]$Destination = "",
    [ValidateSet('deepseek', 'opencode-go', 'opencode')]
    [string]$Provider = 'deepseek',
    [switch]$NoReload,
    [switch]$WhatIf
)

$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrEmpty($Src)) {
    $Src = Join-Path (Split-Path -Parent $PSScriptRoot) "opencode"
}
$Src = $Src.TrimEnd('\')

if ([string]::IsNullOrEmpty($Destination)) {
    $dst = Join-Path $env:USERPROFILE ".config\opencode"
} else {
    $dst = $Destination
}
$dst = $dst.TrimEnd('\')

if (-not (Test-Path -LiteralPath $Src -PathType Container)) {
    Write-Error -Message "Source directory not found: $Src" -ErrorAction Continue
    exit 1
}

# Resolve $Src to its canonical full path. $_.FullName is always absolute, so
# the substring arithmetic below breaks if $Src was passed as a relative path
# (or an 8.3 short name).
$Src = (Resolve-Path -LiteralPath $Src).Path

# Resolve the provider: explicit -Provider > saved .sync-provider in the
# destination > deepseek. The repo's opencode/ template stays DeepSeek-only.
$providerExplicit = $PSBoundParameters.ContainsKey('Provider')
$knownProviders = @('deepseek', 'opencode-go', 'opencode')
$providerSource = 'default'
if ($providerExplicit) { $providerSource = 'explicit' }
if (-not $providerExplicit) {
    $savedMarker = Join-Path $dst '.sync-provider'
    if (Test-Path -LiteralPath $savedMarker -PathType Leaf) {
        $saved = [System.IO.File]::ReadAllText($savedMarker).Trim()
        if ($saved -and ($knownProviders -contains $saved.ToLowerInvariant())) {
            $Provider = $saved
            $providerSource = 'saved'
        }
    }
}
$Provider = $Provider.ToLowerInvariant()
Write-Host "Provider: $Provider ($providerSource)"

$profileTextExtensions = @('.jsonc', '.md', '.json')

function Convert-OpenCodeJsoncForProvider {
    param(
        [string]$Text,
        [string]$ProviderID,
        [string]$ModelID,
        [string]$NewLine
    )
    $commentAnchor = '    // Single-model config:'
    $referencesAnchor = '    "references": {'
    $start = $Text.IndexOf($commentAnchor, [System.StringComparison]::Ordinal)
    $end = $Text.IndexOf($referencesAnchor, [System.StringComparison]::Ordinal)
    if ($start -lt 0 -or $end -le $start) {
        throw 'sync-config: cannot locate the provider section anchors in opencode.jsonc'
    }
    if ($Text.IndexOf($commentAnchor, $start + $commentAnchor.Length, [System.StringComparison]::Ordinal) -ge 0) {
        throw 'sync-config: provider section comment anchor is not unique in opencode.jsonc'
    }
    if ($Text.IndexOf($referencesAnchor, $end + $referencesAnchor.Length, [System.StringComparison]::Ordinal) -ge 0) {
        throw 'sync-config: references anchor is not unique in opencode.jsonc'
    }
    $block = @(
        ('    // Single-model config for provider `' + $ProviderID + '`: the local model key')
        ('    // `deepseek-flash` aliases the provider''s catalog model `' + $ModelID + '` via')
        '    // `modelID`. Agents still differ only by thinking tier, expressed as the'
        '    // provider''s native reasoning-effort variants: #low / #high / #max. The'
        '    // unsuffixed base tier uses the provider default reasoning settings.'
        '    //'
        '    // DeepSeek-specific body/thinking settings are NOT injected here: OpenCode''s'
        '    // gateways serve this model through their own OpenAI-compatible/Responses'
        '    // transport; tiers come from the catalog model''s reasoning-effort'
        '    // variants, inherited through `modelID`.'
        '    "providers": {'
        ('        "' + $ProviderID + '": {')
        '            "models": {'
        '                "deepseek-flash": {'
        ('                    "modelID": "' + $ModelID + '",')
        '                    "capabilities": {'
        '                        "tools": true,'
        '                        "input": ["text", "image"],'
        '                        "output": ["text"]'
        '                    },'
        '                    "limit": {'
        '                        "context": 1000000,'
        '                        "input": 616000,'
        '                        "output": 384000'
        '                    }'
        '                }'
        '            }'
        '        }'
        '    },'
    ) -join $NewLine
    return ($Text.Substring(0, $start) + $block + $NewLine + $Text.Substring($end))
}

function Convert-ProviderText {
    param(
        [string]$Text,
        [string]$ProviderID
    )
    $updated = $Text.Replace('deepseek/deepseek-flash', $ProviderID + '/deepseek-flash')
    $updated = $updated.Replace('opencode.provider.deepseek', 'opencode.provider.' + $ProviderID)
    $updated = $updated.Replace('"provider": "deepseek"', '"provider": "' + $ProviderID + '"')
    return $updated
}

function Find-OpenCodeCli {
    $candidates = @()
    if ($env:OPENCODE_CLI) { $candidates += $env:OPENCODE_CLI }
    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\ai.opencode.desktop\opencode-cli.exe')
        $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\@opencode-aidesktop\opencode-cli.exe')
        $programs = Join-Path $env:LOCALAPPDATA 'Programs'
        if (Test-Path -LiteralPath $programs -PathType Container) {
            $candidates += Get-ChildItem -LiteralPath $programs -Directory -ErrorAction SilentlyContinue |
                ForEach-Object { Join-Path $_.FullName 'opencode-cli.exe' }
        }
    }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $candidate }
    }
    return $null
}

function Invoke-OpenCodeReload {
    $cli = Find-OpenCodeCli
    if (-not $cli) {
        Write-Warning 'opencode-cli.exe not found; configuration copied but not reloaded. Restart OpenCode manually.'
        return
    }
    Write-Host "Reloading OpenCode configuration via $cli"
    $reloadExit = 1
    try {
        & $cli reload
        $reloadExit = $LASTEXITCODE
    } catch {
        Write-Warning ('opencode reload failed: ' + $_.Exception.Message)
    }
    if ($reloadExit -eq 0) {
        Write-Host 'OpenCode configuration reloaded.'
        return
    }
    Write-Warning "opencode reload exited with $reloadExit; trying service restart."
    $restartExit = 1
    try {
        & $cli service restart
        $restartExit = $LASTEXITCODE
    } catch {
        Write-Warning ('opencode service restart failed: ' + $_.Exception.Message)
    }
    if ($restartExit -ne 0) {
        throw "OpenCode reload/restart failed (reload=$reloadExit, restart=$restartExit). Restart OpenCode manually."
    }
    Write-Host 'OpenCode service restarted.'
}

# Copy every file except node_modules and package manifests: plugin
# dependencies and lockfiles belong to the global install, not the repo.
$excludedFromSync = '(^|[\\/])node_modules([\\/]|$)|(^|[\\/])\.git([\\/]|$)|(^|[\\/])__pycache__([\\/]|$)|\.py[co]$|(package(-lock)?\.json|bun\.lockb?|pnpm-lock\.yaml)$'
$filesToCopy = @(Get-ChildItem -Recurse -File -LiteralPath $Src | Where-Object {
    $rel = $_.FullName.Substring($Src.Length + 1)
    $rel -notmatch $excludedFromSync
})

if ($WhatIf) {
    Write-Host "WhatIf: no files written -- would copy $($filesToCopy.Count) file(s) $Src -> $dst"
    $filesToCopy | ForEach-Object { Write-Host ("  " + $_.FullName.Substring($Src.Length + 1)) }
} else {
    foreach ($file in $filesToCopy) {
        $rel = $file.FullName.Substring($Src.Length + 1)
        $target = Join-Path $dst $rel
        New-Item -ItemType Directory -Force -Path (Split-Path $target) | Out-Null
        $ext = [System.IO.Path]::GetExtension($file.Name).ToLowerInvariant()
        if ($Provider -ne 'deepseek' -and ($profileTextExtensions -contains $ext)) {
            $text = [System.IO.File]::ReadAllText($file.FullName)
            $updated = $text
            if (($rel -replace '\\', '/') -eq 'opencode.jsonc') {
                $nl = if ($updated.Contains("`r`n")) { "`r`n" } else { "`n" }
                $updated = Convert-OpenCodeJsoncForProvider -Text $updated -ProviderID $Provider -ModelID 'deepseek-v4.1-flash' -NewLine $nl
            }
            $updated = Convert-ProviderText -Text $updated -ProviderID $Provider
            if (-not ($updated -ceq $text)) {
                [System.IO.File]::WriteAllText($target, $updated, [System.Text.UTF8Encoding]::new($false))
                continue
            }
        }
        Copy-Item -LiteralPath $file.FullName -Destination $target -Force
    }
}

# Resolve $dst to its canonical full path. Get-ChildItem reports the resolved
# long path (e.g. C:\Users\Administrator\...), while a caller may pass an 8.3
# short name (e.g. C:\Users\ADMINI~1\...) as -Destination; without this the
# substring arithmetic below would miscompute relative paths. A real run has
# already created $dst by this point; under -WhatIf it may still be absent, and
# the deletion scan below is then skipped as a clean no-op.
if (Test-Path -LiteralPath $dst -PathType Container) {
    $dst = (Get-Item -LiteralPath $dst).FullName
} else {
    # -WhatIf leaves $dst absent; normalize it as a pure string so the final
    # message is absolute. No disk access, no directory creation.
    $dst = [System.IO.Path]::GetFullPath($dst)
}

if (-not $WhatIf) {
    # Remember the selected provider so later syncs that omit -Provider keep it.
    New-Item -ItemType Directory -Force -Path $dst | Out-Null
    [System.IO.File]::WriteAllText((Join-Path $dst '.sync-provider'), $Provider + "`n", [System.Text.UTF8Encoding]::new($false))
}

# Delete reconciliation: remove target files the repo used to manage but no
# longer does (e.g. skills deleted from the repo). The whole target tree is
# scanned except node_modules and package manifests -- those belong to the
# global install; anything the repo never tracked is left untouched.
#
# $managed = union of (currently tracked paths) and (every path that ever
# appeared in a commit on HEAD). The history log is deliberately unfiltered by
# diff status: with `--diff-filter=D` a deletion that is staged but not yet
# committed is in no commit's diff, so the stale copy would survive the sync
# (that is how a removed dcp.jsonc could linger in the global config dir).
# Every path ever added is "managed", and the delete check below is purely
# "source lacks it".
#
# The log walks HEAD only (no `--all`): files that exist solely on another
# branch are not part of the synced tree, so counting them as managed would
# delete the live copies in the destination.
#
# Paths are relative to the repo's opencode/ dir, with separators normalized
# to `/`.
$repoRoot = Split-Path -Parent $PSScriptRoot
# File copies already happened, so a git failure here must not abort the run:
# downgrade to Continue for this block only. A failed git yields an empty
# $managed, which means no stale file is deleted, and the script exits normally.
$managed = @()
$previousErrorActionPreference = $ErrorActionPreference
try {
    $ErrorActionPreference = 'Continue'
    $managed = @(
        git -C $repoRoot ls-files -- opencode 2>$null
        git -C $repoRoot log --name-only --pretty=format: -- opencode 2>$null
    ) | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' } |
        ForEach-Object { ($_ -replace '^opencode/', '') -replace '\\', '/' } |
        Sort-Object -Unique
} catch {
    $managed = @()
} finally {
    $ErrorActionPreference = $previousErrorActionPreference
}

$toDelete = @()
if (Test-Path -LiteralPath $dst -PathType Container) {
    Get-ChildItem -Recurse -File -Force -LiteralPath $dst | ForEach-Object {
        $rel = ($_.FullName.Substring($dst.Length + 1)) -replace '\\', '/'
        if ($rel -match $excludedFromSync) { return }
        if ($managed -notcontains $rel) { return }
        $srcPath = Join-Path $Src ($rel -replace '/', '\')
        if (-not (Test-Path -LiteralPath $srcPath -PathType Leaf)) {
            $toDelete += $rel
        }
    }
}

if ($toDelete.Count -eq 0) {
    Write-Host "No stale files to remove."
} elseif ($WhatIf) {
    Write-Host "WhatIf: no deletions performed -- would remove $($toDelete.Count) stale file(s):"
    $toDelete | ForEach-Object { Write-Host "  $_" }
} else {
    Write-Host "Stale files to remove:"
    $toDelete | ForEach-Object { Write-Host "  $_" }
    foreach ($rel in $toDelete) {
        Remove-Item -LiteralPath (Join-Path $dst ($rel -replace '/', '\')) -Force
        Write-Host "Removed stale: $rel"
    }
}

if ($WhatIf) {
    Write-Host "WhatIf: no files written, no deletions performed, no reload. $Src -> $dst"
} else {
    Write-Host "Synced $Src -> $dst"
    if (-not $NoReload) {
        Invoke-OpenCodeReload
    }
}
