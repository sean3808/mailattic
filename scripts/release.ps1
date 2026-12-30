<#
.SYNOPSIS
  Release a verified global bes snapshot under an annotated date-based tag.

.DESCRIPTION
  This script is dot-sourceable so its validation and orchestration functions can
  be exercised in isolated test repositories. Direct execution invokes the full
  release workflow defined by Invoke-BesRelease.
#>

param(
    [string]$Tag,
    [string]$Remote = 'origin'
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# Local-only recipient rebuild tests (gitignored, not run by CI).
# A missing file (e.g., in a fresh clone) fails closed on purpose so releases
# cannot silently skip local-only verification.
$LocalOnlyTargetedTestPaths = @(
    'tests/test_recipient_rebuild_audit.py',
    'tests/test_recipient_rebuild_apply.py'
)

function Invoke-GitCapture {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string[]]$Arguments,
        [int[]]$AllowedExitCodes = @(0)
    )

    Push-Location -LiteralPath $RepoRoot
    try {
        $output = @(& git @Arguments 2>&1)
        $exitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }

    if ($exitCode -notin $AllowedExitCodes) {
        $detail = ($output | ForEach-Object { $_.ToString() }) -join [Environment]::NewLine
        throw "git $($Arguments -join ' ') failed with exit code $exitCode. $detail"
    }

    [pscustomobject]@{
        ExitCode = $exitCode
        Output = (($output | ForEach-Object { $_.ToString() }) -join [Environment]::NewLine).Trim()
    }
}

function Test-BesReleaseTag {
    param(
        [Parameter(Mandatory)]
        [string]$Tag
    )

    if ($Tag -notmatch '^bes-v(?<year>\d{4})\.(?<month>\d{2})\.(?<day>\d{2})\.(?<sequence>[1-9]\d*)$') {
        return $false
    }

    $dateText = "$($Matches.year).$($Matches.month).$($Matches.day)"
    $parsedDate = [datetime]::MinValue
    return [datetime]::TryParseExact(
        $dateText,
        'yyyy.MM.dd',
        [System.Globalization.CultureInfo]::InvariantCulture,
        [System.Globalization.DateTimeStyles]::None,
        [ref]$parsedDate
    )
}

function Assert-ReleasePreconditions {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string]$Tag,
        [Parameter(Mandatory)]
        [string]$Remote
    )

    $resolvedRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
    $gitRootResult = Invoke-GitCapture -RepoRoot $resolvedRoot -Arguments @(
        'rev-parse', '--show-toplevel'
    )
    $gitRoot = (Resolve-Path -LiteralPath $gitRootResult.Output).Path
    if ($gitRoot -ne $resolvedRoot) {
        throw "RepoRoot must be the Git repository root: $gitRoot"
    }

    if (-not (Test-BesReleaseTag -Tag $Tag)) {
        throw "Invalid release tag '$Tag'. Expected bes-vYYYY.MM.DD.N with a valid date and positive sequence."
    }

    $branch = (Invoke-GitCapture -RepoRoot $resolvedRoot -Arguments @(
        'symbolic-ref', '--quiet', '--short', 'HEAD'
    )).Output
    if ($branch -ne 'main') {
        throw "Release must run on main; current branch is '$branch'."
    }

    $worktree = (Invoke-GitCapture -RepoRoot $resolvedRoot -Arguments @(
        'status', '--porcelain', '--untracked-files=all'
    )).Output
    if ($worktree) {
        throw "Release requires a clean worktree, including untracked files."
    }

    $remoteCheck = Invoke-GitCapture -RepoRoot $resolvedRoot -Arguments @(
        'remote', 'get-url', $Remote
    ) -AllowedExitCodes @(0, 2, 128)
    if ($remoteCheck.ExitCode -ne 0) {
        throw "Git remote '$Remote' is not configured or cannot be resolved."
    }

    $localTag = Invoke-GitCapture -RepoRoot $resolvedRoot -Arguments @(
        'show-ref', '--verify', '--quiet', "refs/tags/$Tag"
    ) -AllowedExitCodes @(0, 1)
    if ($localTag.ExitCode -eq 0) {
        throw "Release tag '$Tag' already exists locally."
    }

    $remoteTag = Invoke-GitCapture -RepoRoot $resolvedRoot -Arguments @(
        'ls-remote', '--exit-code', '--tags', $Remote, "refs/tags/$Tag"
    ) -AllowedExitCodes @(0, 2)
    if ($remoteTag.ExitCode -eq 0) {
        throw "Release tag '$Tag' already exists on remote '$Remote'."
    }

    return (Invoke-GitCapture -RepoRoot $resolvedRoot -Arguments @(
        'rev-parse', '--verify', 'HEAD^{commit}'
    )).Output
}

function Assert-ReleaseSnapshot {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string]$ExpectedCommit
    )

    $currentBranch = (Invoke-GitCapture -RepoRoot $RepoRoot -Arguments @(
        'symbolic-ref', '--quiet', '--short', 'HEAD'
    )).Output
    if ($currentBranch -ne 'main') {
        throw "Release branch changed away from main to '$currentBranch'."
    }

    $currentCommit = (Invoke-GitCapture -RepoRoot $RepoRoot -Arguments @(
        'rev-parse', '--verify', 'HEAD^{commit}'
    )).Output
    if ($currentCommit -ne $ExpectedCommit) {
        throw "Release HEAD changed from '$ExpectedCommit' to '$currentCommit'."
    }

    $worktree = (Invoke-GitCapture -RepoRoot $RepoRoot -Arguments @(
        'status', '--porcelain', '--untracked-files=all'
    )).Output
    if ($worktree) {
        throw 'Release worktree changed after initial validation.'
    }
}

function Get-MatchingPackageManifest {
    param(
        [Parameter(Mandatory)]
        [string]$SourceRoot,
        [Parameter(Mandatory)]
        [string]$InstalledRoot
    )

    $resolvedSource = (Resolve-Path -LiteralPath $SourceRoot).Path
    $resolvedInstalled = (Resolve-Path -LiteralPath $InstalledRoot).Path
    $entries = [System.Collections.Generic.List[string]]::new()

    $sourceFiles = @(
        Get-ChildItem -LiteralPath $resolvedSource -Recurse -File |
            Where-Object {
                $_.Extension -ne '.pyc' -and
                $_.FullName -notmatch '(^|[\\/])__pycache__([\\/]|$)'
            } |
            Sort-Object {
                [IO.Path]::GetRelativePath($resolvedSource, $_.FullName)
            }
    )

    if ($sourceFiles.Count -eq 0) {
        throw "Source package contains no releasable files: $resolvedSource"
    }

    foreach ($sourceFile in $sourceFiles) {
        $relativePath = [IO.Path]::GetRelativePath(
            $resolvedSource,
            $sourceFile.FullName
        )
        $installedFile = Join-Path $resolvedInstalled $relativePath
        if (-not (Test-Path -LiteralPath $installedFile -PathType Leaf)) {
            throw "Installed package is missing '$relativePath'."
        }

        $sourceHash = (Get-FileHash -LiteralPath $sourceFile.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        $installedHash = (Get-FileHash -LiteralPath $installedFile -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($sourceHash -ne $installedHash) {
            throw "Installed package mismatch for '$relativePath'."
        }

        $portablePath = $relativePath.Replace('\', '/')
        $entries.Add(('{0}:{1}' -f $portablePath, $sourceHash))
    }

    $manifestText = $entries -join [char]10
    $manifestBytes = [Text.Encoding]::UTF8.GetBytes($manifestText)
    $manifestHash = [Security.Cryptography.SHA256]::HashData($manifestBytes)
    return [Convert]::ToHexString($manifestHash).ToLowerInvariant()
}

function Get-InstalledPackagePath {
    param(
        [string]$ToolPythonOverride
    )

    if ($ToolPythonOverride) {
        $toolPython = (Resolve-Path -LiteralPath $ToolPythonOverride).Path
    } else {
        $toolDirOutput = @(& uv tool dir 2>&1)
        if ($LASTEXITCODE -ne 0) {
            throw "uv tool dir failed with exit code $LASTEXITCODE."
        }
        $toolRoot = ($toolDirOutput | ForEach-Object { $_.ToString() }) -join ''
        $toolRoot = $toolRoot.Trim()
        if (-not $toolRoot) {
            throw 'uv tool dir returned an empty path.'
        }
        $toolPython = Join-Path $toolRoot 'mailattic\Scripts\python.exe'
        if (-not (Test-Path -LiteralPath $toolPython -PathType Leaf)) {
            throw "The isolated uv tool Python was not found: $toolPython"
        }
    }

    $importCode = 'import mailattic, pathlib; print(pathlib.Path(mailattic.__file__).resolve().parent)'
    $packageOutput = @(& $toolPython -I -c $importCode 2>&1)
    if ($LASTEXITCODE -ne 0) {
        $detail = ($packageOutput | ForEach-Object { $_.ToString() }) -join [Environment]::NewLine
        throw "Unable to import mailattic with the uv tool Python. $detail"
    }
    $packagePath = ($packageOutput | ForEach-Object { $_.ToString() }) -join ''
    $packagePath = $packagePath.Trim()
    if (-not (Test-Path -LiteralPath $packagePath -PathType Container)) {
        throw "Installed package path does not exist: $packagePath"
    }
    return (Resolve-Path -LiteralPath $packagePath).Path
}

function Assert-InstalledRelease {
    param(
        [Parameter(Mandatory)]
        [string]$SourceRoot,
        [Parameter(Mandatory)]
        [string]$InstalledPackageRoot,
        [Parameter(Mandatory)]
        [string]$Tag,
        [Parameter(Mandatory)]
        [string]$BesExecutable
    )

    @(& $BesExecutable --help 2>&1) | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Global bes --help failed with exit code $LASTEXITCODE."
    }

    $versionOutput = @(& $BesExecutable --version 2>&1)
    if ($LASTEXITCODE -ne 0) {
        throw "Global bes --version failed with exit code $LASTEXITCODE."
    }
    $installedVersion = (($versionOutput | ForEach-Object { $_.ToString() }) -join [Environment]::NewLine).Trim()
    if ($installedVersion -cne $Tag) {
        throw "Global bes --version reports '$installedVersion', expected '$Tag'."
    }

    $manifestParameters = @{
        SourceRoot = $SourceRoot
        InstalledRoot = $InstalledPackageRoot
    }
    return Get-MatchingPackageManifest @manifestParameters
}

function Assert-InstalledSkill {
    # The installed skill is exactly the tracked skills/mailattic/ of the release commit.
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string]$SkillRoot
    )

    $prefix = 'skills/mailattic/'
    $listed = (Invoke-GitCapture -RepoRoot $RepoRoot -Arguments @(
        '-c', 'core.quotepath=false', 'ls-files', '--', $prefix
    )).Output
    $tracked = @($listed -split '\r?\n' | Where-Object { $_ })
    if ($tracked.Count -eq 0) {
        throw "No tracked skill files under $prefix."
    }
    if (-not (Test-Path -LiteralPath $SkillRoot -PathType Container)) {
        throw "Installed skill folder is missing: $SkillRoot"
    }

    $expected = @($tracked | ForEach-Object { $_.Substring($prefix.Length) })
    foreach ($relativePath in $expected) {
        $installedFile = Join-Path $SkillRoot $relativePath
        if (-not (Test-Path -LiteralPath $installedFile -PathType Leaf)) {
            throw "Installed skill is missing '$relativePath'."
        }
        $sourceHash = (Get-FileHash -LiteralPath (Join-Path $RepoRoot "$prefix$relativePath")).Hash
        if ($sourceHash -ne (Get-FileHash -LiteralPath $installedFile).Hash) {
            throw "Installed skill mismatch for '$relativePath'."
        }
    }

    # Running an installed script or compiling on install may leave __pycache__.
    $root = (Resolve-Path -LiteralPath $SkillRoot).Path
    $extra = @(
        Get-ChildItem -LiteralPath $root -Recurse -File -Force |
            ForEach-Object { [IO.Path]::GetRelativePath($root, $_.FullName).Replace('\', '/') } |
            Where-Object { $_ -notmatch '(^|/)__pycache__/' -and $_ -cnotin $expected }
    )
    if ($extra.Count -gt 0) {
        throw "Installed skill has files the release commit does not track: $($extra -join ', ')"
    }
}

function Get-ReleaseEvidencePath {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot
    )

    $gitPath = (Invoke-GitCapture -RepoRoot $RepoRoot -Arguments @(
        'rev-parse', '--git-path', 'bes-release-state.json'
    )).Output
    if ([IO.Path]::IsPathRooted($gitPath)) {
        return [IO.Path]::GetFullPath($gitPath)
    }
    return [IO.Path]::GetFullPath((Join-Path $RepoRoot $gitPath))
}

function Write-ReleaseEvidence {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string]$Tag,
        [Parameter(Mandatory)]
        [string]$Commit,
        [Parameter(Mandatory)]
        [string]$ManifestHash
    )

    $evidencePath = Get-ReleaseEvidencePath -RepoRoot $RepoRoot
    $temporaryPath = "$evidencePath.tmp"
    $evidence = [ordered]@{
        schema_version = 1
        tag = $Tag
        commit = $Commit
        verified_at = [DateTimeOffset]::UtcNow.ToString(
            'yyyy-MM-ddTHH:mm:ss.fffZ',
            [Globalization.CultureInfo]::InvariantCulture
        )
        source_manifest_sha256 = $ManifestHash
    }
    $json = $evidence | ConvertTo-Json -Compress

    try {
        [IO.File]::WriteAllText(
            $temporaryPath,
            $json,
            [Text.UTF8Encoding]::new($false)
        )
        [IO.File]::Move($temporaryPath, $evidencePath, $true)
    } finally {
        if (Test-Path -LiteralPath $temporaryPath -PathType Leaf) {
            Remove-Item -LiteralPath $temporaryPath -Force
        }
    }

    return $evidencePath
}

function Get-ReleaseEvidenceSnapshot {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot
    )

    $evidencePath = Get-ReleaseEvidencePath -RepoRoot $RepoRoot
    $existed = Test-Path -LiteralPath $evidencePath -PathType Leaf
    $bytes = if ($existed) {
        [IO.File]::ReadAllBytes($evidencePath)
    } else {
        $null
    }
    return [PSCustomObject]@{
        Path = $evidencePath
        Existed = $existed
        Bytes = $bytes
    }
}

function Restore-ReleaseEvidenceSnapshot {
    param(
        [Parameter(Mandatory)]
        [PSCustomObject]$Snapshot
    )

    $temporaryPath = "$($Snapshot.Path).restore.tmp"
    try {
        if ($Snapshot.Existed) {
            [IO.File]::WriteAllBytes($temporaryPath, $Snapshot.Bytes)
            [IO.File]::Move($temporaryPath, $Snapshot.Path, $true)
        } elseif (Test-Path -LiteralPath $Snapshot.Path -PathType Leaf) {
            Remove-Item -LiteralPath $Snapshot.Path -Force
        }
    } finally {
        if (Test-Path -LiteralPath $temporaryPath -PathType Leaf) {
            Remove-Item -LiteralPath $temporaryPath -Force
        }
    }
}

function Write-ReleaseStage {
    param(
        [Parameter(Mandatory)]
        [int]$Number,
        [Parameter(Mandatory)]
        [string]$Message
    )

    Write-Host ("[release] {0}/9 {1}" -f $Number, $Message)
}

function Invoke-PytestLauncher {
    param(
        [Parameter(Mandatory)]
        [string]$LauncherPath,
        [Parameter(Mandatory)]
        [string[]]$Arguments
    )

    & pwsh -NoProfile -File $LauncherPath @Arguments
    $launcherExitCode = $LASTEXITCODE
    if ($launcherExitCode -ne 0) {
        $argText = $Arguments -join ' '
        throw (
            "scripts\invoke-pytest.ps1 $argText (canonical pytest gate) " +
            "failed with exit code $launcherExitCode."
        )
    }
}

function Get-HostedFullStatus {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [string]$Commit
    )

    $statusScript = Join-Path $RepoRoot 'scripts\hosted_full_status.py'
    if (-not (Test-Path -LiteralPath $statusScript -PathType Leaf)) {
        return [pscustomobject]@{
            Ok = $false
            Error = "Hosted-full status script was not found: $statusScript"
            Payload = $null
        }
    }

    $args = @('--locked', '--exact', 'python', $statusScript)
    if ($Commit) {
        $args += @('--commit', $Commit)
    }

    $stdoutLines = [System.Collections.Generic.List[string]]::new()
    $stderrLines = [System.Collections.Generic.List[string]]::new()
    Push-Location -LiteralPath $RepoRoot
    $previousEncoding = $env:PYTHONIOENCODING
    try {
        $env:PYTHONIOENCODING = 'utf-8'
        $global:LASTEXITCODE = 0
        & uv run @args 2>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) {
                $stderrLines.Add($_.ToString())
            } else {
                $stdoutLines.Add($_.ToString())
            }
        }
        $exitCode = $LASTEXITCODE
    } finally {
        $env:PYTHONIOENCODING = $previousEncoding
        Pop-Location
    }

    if ($exitCode -ne 0) {
        $detail = ($stderrLines -join [Environment]::NewLine).Trim()
        if (-not $detail) {
            $detail = ($stdoutLines -join [Environment]::NewLine).Trim()
        }
        return [pscustomobject]@{
            Ok = $false
            Error = "hosted_full_status.py failed (exit $exitCode): $detail"
            Payload = $null
        }
    }

    $jsonText = ($stdoutLines -join [Environment]::NewLine).Trim()
    try {
        $payload = $jsonText | ConvertFrom-Json
    } catch {
        return [pscustomobject]@{
            Ok = $false
            Error = "hosted_full_status.py returned invalid JSON: $jsonText"
            Payload = $null
        }
    }

    return [pscustomobject]@{
        Ok = $true
        Error = $null
        Payload = $payload
    }
}

function Invoke-ReleaseTests {
    <#
    .SYNOPSIS
      Require a green hosted-full for HEAD, then
      always run the local-only recipient rebuild tests via -Route Targeted.

    .DESCRIPTION
      Release queries `scripts/hosted_full_status.py` for HEAD.
      Only a successful `hosted-full` lets the release continue. When it is
      queued, in progress, not found, or failed, or when the lookup itself
      fails, the release stops; this computer never runs the full suite instead.
      After a success, the gitignored local-only recipient rebuild test files
      run through `-Route Targeted` of `scripts/invoke-pytest.ps1` (the
      canonical pytest gate).

      Any non-zero exit code from the launcher -- an ordinary pytest
      failure, lock contention (17), or a runtime root whose volume cannot
      be established (18) -- is surfaced as a thrown release-test-stage
      failure, which
      Invoke-BesRelease propagates before reinstall, evidence, tag creation,
      or push ever run.
    #>
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [string]$Commit
    )

    $launcherPath = Join-Path $RepoRoot 'scripts\invoke-pytest.ps1'
    if (-not (Test-Path -LiteralPath $launcherPath -PathType Leaf)) {
        throw "Canonical pytest launcher was not found: $launcherPath"
    }

    $lookup = Get-HostedFullStatus -RepoRoot $RepoRoot -Commit $Commit
    if (-not $lookup.Ok) {
        throw "$($lookup.Error); release stopped. Fix the lookup error and rerun the release."
    }

    $payload = $lookup.Payload
    $runNote = if ($payload.url) { " ($($payload.url))" } else { '' }
    switch ($payload.state) {
        'success' {
            Write-Host "[release] Accepted hosted-full run: $($payload.url); skipping local Full"
        }
        'failed' {
            throw "hosted-full failed ($($payload.conclusion)) for commit $Commit ($($payload.url)); release stopped."
        }
        { $_ -in @('queued', 'in_progress') } {
            $reason = $payload.state.Replace('_', ' ')
            throw "hosted-full $reason for commit $Commit$runNote; release stopped. Please wait for CI to turn green, then rerun the release."
        }
        'not_found' {
            throw "hosted-full not found for commit $Commit; release stopped. Trigger it with 'gh workflow run ci.yml --ref main', then rerun the release once it is green."
        }
        default {
            throw "Unexpected hosted-full state '$($payload.state)' for commit $Commit."
        }
    }

    Invoke-PytestLauncher -LauncherPath $launcherPath -Arguments (
        @('-Route', 'Targeted') + $LocalOnlyTargetedTestPaths
    )
}

function Invoke-GlobalReinstall {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string]$Tag
    )

    $reinstallPath = [IO.Path]::GetFullPath(
        (Join-Path $RepoRoot 'scripts\reinstall-global.ps1')
    )
    if (-not (Test-Path -LiteralPath $reinstallPath -PathType Leaf)) {
        throw "Global reinstall script was not found: $reinstallPath"
    }

    & $reinstallPath -Tag $Tag
    if (-not $?) {
        throw 'reinstall-global.ps1 failed.'
    }
}

function New-ReleaseTag {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string]$Tag,
        [Parameter(Mandatory)]
        [string]$Commit
    )

    Invoke-GitCapture -RepoRoot $RepoRoot -Arguments @(
        'tag', '-a', $Tag, $Commit, '-m', "bes release $Tag"
    ) | Out-Null
}

function Invoke-AtomicReleasePush {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string]$Tag,
        [Parameter(Mandatory)]
        [string]$Remote
    )

    Invoke-GitCapture -RepoRoot $RepoRoot -Arguments @(
        'push', '--atomic', $Remote, 'main', "refs/tags/$Tag"
    ) | Out-Null
}

function New-GitHubRelease {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string]$Tag
    )

    Push-Location -LiteralPath $RepoRoot
    try {
        $global:LASTEXITCODE = 0
        $output = @(& gh release create $Tag --verify-tag --generate-notes 2>&1)
        $exitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }

    if ($exitCode -ne 0) {
        $detail = ($output | ForEach-Object { $_.ToString() }) -join [Environment]::NewLine
        throw "gh release create $Tag --verify-tag --generate-notes failed with exit code $exitCode. $detail"
    }
}

function Invoke-BesRelease {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [Parameter(Mandatory)]
        [string]$Tag,
        [string]$Remote = 'origin'
    )

    $resolvedRoot = (Resolve-Path -LiteralPath $RepoRoot).Path

    Write-ReleaseStage -Number 1 -Message 'Validate release inputs'
    $preconditionParameters = @{
        RepoRoot = $resolvedRoot
        Tag = $Tag
        Remote = $Remote
    }
    $releaseCommit = Assert-ReleasePreconditions @preconditionParameters

    Write-ReleaseStage -Number 2 -Message 'Verify tests (hosted-full, plus local-only Targeted)'
    Invoke-ReleaseTests -RepoRoot $resolvedRoot -Commit $releaseCommit

    Write-ReleaseStage -Number 3 -Message 'Reinstall global bes'
    Invoke-GlobalReinstall -RepoRoot $resolvedRoot -Tag $Tag

    Write-ReleaseStage -Number 4 -Message 'Verify installed snapshot'
    $installedPackage = Get-InstalledPackagePath
    $sourcePackage = Join-Path $resolvedRoot 'src\mailattic'
    $verificationParameters = @{
        SourceRoot = $sourcePackage
        InstalledPackageRoot = $installedPackage
        Tag = $Tag
        # The bes of this very install: PATH may find another one first.
        BesExecutable = [IO.Path]::GetFullPath(
            (Join-Path $installedPackage '..\..\..\Scripts\bes.exe')
        )
    }
    $manifestHash = Assert-InstalledRelease @verificationParameters
    Assert-ReleaseSnapshot -RepoRoot $resolvedRoot -ExpectedCommit $releaseCommit

    Write-ReleaseStage -Number 5 -Message 'Verify installed skill'
    $installedSkill = Join-Path $installedPackage 'skills\mailattic'
    Assert-InstalledSkill -RepoRoot $resolvedRoot -SkillRoot $installedSkill
    Assert-ReleaseSnapshot -RepoRoot $resolvedRoot -ExpectedCommit $releaseCommit

    Write-ReleaseStage -Number 6 -Message 'Write local release evidence'
    $evidenceSnapshot = Get-ReleaseEvidenceSnapshot -RepoRoot $resolvedRoot
    $evidenceParameters = @{
        RepoRoot = $resolvedRoot
        Tag = $Tag
        Commit = $releaseCommit
        ManifestHash = $manifestHash
    }
    $evidencePath = Write-ReleaseEvidence @evidenceParameters
    Write-Host "[release] Evidence: $evidencePath"

    Write-ReleaseStage -Number 7 -Message 'Create annotated release tag'
    try {
        New-ReleaseTag -RepoRoot $resolvedRoot -Tag $Tag -Commit $releaseCommit
    } catch {
        $tagError = $_.Exception.Message
        try {
            Restore-ReleaseEvidenceSnapshot -Snapshot $evidenceSnapshot
        } catch {
            throw (
                "Local installation was verified, but tag '$Tag' was not created and " +
                "release evidence could not be restored. Tag cause: $tagError. " +
                "Restore cause: $($_.Exception.Message)"
            )
        }
        throw (
            "Local installation was verified, but tag '$Tag' was not created. " +
            "Release evidence was restored. Cause: $tagError"
        )
    }

    Write-ReleaseStage -Number 8 -Message 'Atomically push main and release tag'
    try {
        $pushParameters = @{
            RepoRoot = $resolvedRoot
            Tag = $Tag
            Remote = $Remote
        }
        Invoke-AtomicReleasePush @pushParameters
    } catch {
        $retry = "git push --atomic $Remote main refs/tags/$Tag"
        throw (
            "Local deployment, evidence, and tag succeeded, but the remote release did not complete. " +
            "Retry with: $retry. Cause: $($_.Exception.Message)"
        )
    }

    Write-ReleaseStage -Number 9 -Message 'Create GitHub Release'
    try {
        New-GitHubRelease -RepoRoot $resolvedRoot -Tag $Tag
    } catch {
        $retry = "gh release create $Tag --verify-tag --generate-notes"
        throw (
            "Local deployment, evidence, tag, and remote push succeeded, but GitHub Release creation failed. " +
            "The tag was NOT rolled back. Retry with: $retry. Cause: $($_.Exception.Message)"
        )
    }

    Write-Host "[release] Complete: $Tag at $releaseCommit"
}

if ($MyInvocation.InvocationName -ne '.') {
    if (-not $Tag) {
        Write-Error "-Tag is required. Example: -Tag bes-v2026.07.18.1"
        exit 2
    }
    try {
        $repoRoot = Split-Path -Parent $PSScriptRoot
        Invoke-BesRelease -RepoRoot $repoRoot -Tag $Tag -Remote $Remote
    } catch {
        [Console]::Error.WriteLine("[release] ERROR: $($_.Exception.Message)")
        exit 1
    }
}
