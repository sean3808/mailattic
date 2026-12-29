<#
.SYNOPSIS
  Canonical pytest launcher: one serialized entry point for every documented
  pytest route (targeted, quick, full, full-sequential, full-coverage).

.DESCRIPTION
  This is the single public interface agents, docs, and release orchestration
  must use to run pytest. It:

  1. Validates -Route/-Target before touching anything else (invalid
     combinations exit 2 before any environment mutation, lock acquisition,
     or child process launch).
  2. Resolves the repository root from this script's own location, so the
     launcher behaves the same regardless of the caller's working directory.
  3. Maps -Route to the exact accepted `uv run --locked --exact pytest`
     argument vector -- these MUST stay byte-for-byte identical to the
     documented contract. An explicit -RuntimeRoot also appends a basetemp
     argument pointing at that root's pytest leaf (see the -RuntimeRoot note
     below).
  4. Delegates to Invoke-InProjectToolEnvironment (scripts/project-tool-environment.ps1),
     which resolves/validates the runtime root, creates the seven managed
     runtime leaves, acquires the cross-process pytest lock, points
     TEMP/TMP/TMPDIR/UV_CACHE_DIR/XDG_CACHE_HOME/PRE_COMMIT_HOME at their
     leaves, launches uv, and restores the caller's CWD/environment
     afterward regardless of outcome.
  5. Propagates the child's exit code unchanged.

.PARAMETER Route
  One of Targeted, Quick, Full, FullSequential, FullCoverage.

  FullCoverage emits the Full vector byte-for-byte and appends only coverage
  instrumentation and reporting options. It exists so coverage measures the
  same execution the release gate measures; a bypass would not merely weaken
  the single-entry-point contract, it would invalidate the numbers.

.PARAMETER CoverageRunId
  Required with -Route FullCoverage; rejected for
  every other route. A run ID, NOT a path. The launcher resolves the coverage
  artifact root itself from the repository-owned runtime-root configuration
  and derives the staging directory by joining this ID beneath it. A
  caller-supplied path could not be validated: from one path the launcher
  cannot tell which ancestor is the approved root, nor whether the directory
  belongs to this run, another run, or a forged sibling.

  The derived directory must be freshly created and hold exactly one entry,
  the run-descriptor.json its creator wrote.

.PARAMETER Target
  One or more explicit paths or pytest node IDs. Required when -Route is
  Targeted; rejected for every other route. All three of these invocation
  shapes are supported: `-Target onePath`, `-Target pathA pathB` (one flag,
  several bare values), and bare trailing tokens with no -Target flag at
  all (`-Route Targeted pathA pathB`). An unrecognized token starting with
  `-` is rejected with exit 2 rather than forwarded to pytest.

.PARAMETER RuntimeRoot
  Optional absolute override for the project runtime root, for a future
  checkout whose repository volume is unsuitable. When given, pytest's own
  basetemp moves with it: the launcher appends an explicit
  `--basetemp=<runtime root>/pytest`, because that one path comes from the
  static repo-relative addopts rather than from an environment variable the
  helper can point elsewhere. See scripts/project-tool-environment.ps1 for
  the safety check this triggers.
  Known boundary: pytest's cache directory does NOT move with it. The tracked
  `cache_dir` in pyproject.toml is repo-relative and no override is appended
  for it, so an explicit -RuntimeRoot still leaves cache metadata under
  <repo>/.project-runtime/pytest-cache. Recorded rather than fixed, because
  the situation this override exists for -- a repository volume unsuitable
  for test I/O -- was retired along with the system-drive guard on 2026-08-21
  (docs/decisions/D-20260821-1-retire-system-drive-hardware-guard.md), and the
  cache is rebuildable state rather than evidence. Should that situation
  return: declare an eighth managed leaf `pytest-cache` in
  scripts/project-tool-environment.ps1 and append `-o cache_dir=<that leaf>`
  next to the basetemp argument, with the leaf-distinctness contract test
  extended to cover it.
  Always addressed by an explicit -RuntimeRoot flag; it never captures a
  positional/bare argument (see the parsing note below).

.EXAMPLE
  pwsh -NoProfile -File scripts/invoke-pytest.ps1 -Route Targeted tests/test_invoke_pytest.py

.EXAMPLE
  pwsh -NoProfile -File scripts/invoke-pytest.ps1 -Route Targeted tests/test_a.py::test_one tests/test_b.py

.EXAMPLE
  pwsh -NoProfile -File scripts/invoke-pytest.ps1 -Route Targeted -Target tests/test_a.py::test_one tests/test_b.py

.EXAMPLE
  pwsh -NoProfile -File scripts/invoke-pytest.ps1 -Route Quick

.EXAMPLE
  pwsh -NoProfile -File scripts/invoke-pytest.ps1 -Route Full

.EXAMPLE
  pwsh -NoProfile -File scripts/invoke-pytest.ps1 -Route FullSequential

.EXAMPLE
  # Callers do not invoke this route by hand: the staging directory and its run
  # descriptor must already exist. The measure-test-metrics job in
  # .github/workflows/ci.yml creates both and then calls this.
  pwsh -NoProfile -File scripts/invoke-pytest.ps1 -Route FullCoverage -CoverageRunId a1b2c3d4

.OUTPUTS
  Exits with the child pytest process's exit code on a normal run. Exits 2
  for an invalid -Route/-Target/-CoverageRunId combination (rejected before
  any tool launch). Exits 17 on pytest-lock contention and 18 for an unsafe
  (unestablishable-volume or reparse-escaping) runtime root or coverage
  artifact path. Exits 19 when the derived coverage staging directory is
  missing, holds anything besides its run descriptor, or its descriptor's
  identity does not match the invocation. All of these are raised before uv
  or pytest ever starts, and the staging-directory checks run while the
  project pytest lock is held, immediately before pytest launches.
#>
# This script declares NO param block on purpose: every argument arrives
# unparsed in $args and is classified manually below.
#
# Declaring -Route/-RuntimeRoot/-Target as ordinary named parameters was
# verified (throwaway probe script) to break targeting in two ways, even with
# PositionalBinding=$false and -Target marked ValueFromRemainingArguments: a
# bare trailing token intended for -Target gets bound to -RuntimeRoot instead
# whenever -RuntimeRoot has not been given a value yet, and an explicit
# `-Target a b` throws "A positional parameter cannot be found that accepts
# argument 'b'" because a parameter that already bound one value by name is
# not reconsidered for ValueFromRemainingArguments.
#
# Collecting into a single [Parameter(ValueFromRemainingArguments)] variable
# fixes those two, but makes this an advanced script, which silently adds the
# PowerShell common parameters: a token like `-p` is then rejected by the
# binder as an ambiguous prefix of -ProgressAction/-PipelineVariable before
# this script's body ever runs, so the unknown-option guard below could never
# see it. With no param block at all, every token -- including `-p` -- reaches
# that guard, which is what makes its rejection contract universal.
$RawArguments = $args

$ErrorActionPreference = 'Stop'

$validRoutes = @('Targeted', 'Quick', 'Full', 'FullSequential', 'FullCoverage')

$Route = $null
$RuntimeRoot = $null
$CoverageRunId = $null
$Target = @()
$TargetFlagSeen = $false

$index = 0
while ($index -lt $RawArguments.Count) {
    $current = $RawArguments[$index]
    if ($current -eq '-Route' -or $current -eq '-RuntimeRoot' -or $current -eq '-CoverageRunId') {
        $flag = $current
        $index++
        if ($index -ge $RawArguments.Count) {
            [Console]::Error.WriteLine("[invoke-pytest] $flag requires a value.")
            exit 2
        }
        $value = $RawArguments[$index]
        # A value slot must not silently swallow a dash-prefixed token: doing
        # so is the one remaining way an unknown option could disappear
        # without reaching the guard below (and, when a later occurrence of
        # the same flag overwrites this one, without failing at all).
        if ($value -like '-*') {
            [Console]::Error.WriteLine(
                "[invoke-pytest] $flag requires a value, but the next token is '$value'; values may not start with '-'."
            )
            exit 2
        }
        switch ($flag) {
            '-Route' { $Route = $value }
            '-RuntimeRoot' { $RuntimeRoot = $value }
            '-CoverageRunId' { $CoverageRunId = $value }
        }
        $index++
    } elseif ($current -eq '-Target') {
        # The flag token itself is only a marker; every following bare
        # token (until the next recognized flag) is collected below. Its
        # presence is recorded separately so `-Target` with no values still
        # counts as "-Target was given" for the route validation below.
        $TargetFlagSeen = $true
        $index++
    } elseif ($current -like '-*' -or $current -like '@*') {
        # An unrecognized dash-prefixed token must never be forwarded as a
        # pytest target: doing so would let a caller smuggle arbitrary pytest
        # options (e.g. --basetemp=C:\...) past the isolation contract this
        # launcher exists to enforce. `@` is rejected for the same reason:
        # pytest expands `@file` as a response file (verified against the
        # locked pytest 9.0.3), so its contents would reach pytest unchecked.
        [Console]::Error.WriteLine(
            "[invoke-pytest] Unknown option '$current'; only -Route, -Target, -RuntimeRoot, and -CoverageRunId are accepted, and a target may not start with '@'."
        )
        exit 2
    } else {
        $Target += $current
        $index++
    }
}

if (-not $Route) {
    [Console]::Error.WriteLine('[invoke-pytest] -Route is required and must be one of: ' + ($validRoutes -join ', '))
    exit 2
}
if ($validRoutes -notcontains $Route) {
    [Console]::Error.WriteLine("[invoke-pytest] -Route '$Route' is invalid; must be one of: " + ($validRoutes -join ', '))
    exit 2
}

# Parameter validation happens first and unconditionally, before this script
# dot-sources the environment helper, creates any runtime leaf, acquires the
# pytest lock, or launches any child process.
if ($Route -eq 'Targeted') {
    if (-not $Target -or $Target.Count -eq 0) {
        [Console]::Error.WriteLine(
            '[invoke-pytest] -Target is required and must name one or more explicit paths or node IDs when -Route Targeted is used.'
        )
        exit 2
    }
} elseif ($TargetFlagSeen -or ($Target -and $Target.Count -gt 0)) {
    # Both the flag and any collected value count: `-Route Quick -Target`
    # with the marker alone must be rejected too, or a caller could pass the
    # flag for a non-targeted route and have it silently ignored.
    [Console]::Error.WriteLine(
        "[invoke-pytest] -Target is only valid together with -Route Targeted (received -Route $Route)."
    )
    exit 2
}

if ($Route -eq 'FullCoverage') {
    if (-not $CoverageRunId) {
        [Console]::Error.WriteLine(
            '[invoke-pytest] -CoverageRunId is required when -Route FullCoverage is used.'
        )
        exit 2
    }
    # The run ID becomes one path segment below the artifact root, so it may
    # hold nothing that can leave that segment.
    if ($CoverageRunId -notmatch '^[A-Za-z0-9][A-Za-z0-9-]*$') {
        [Console]::Error.WriteLine(
            "[invoke-pytest] -CoverageRunId '$CoverageRunId' is invalid; it must match ^[A-Za-z0-9][A-Za-z0-9-]*$."
        )
        exit 2
    }
} elseif ($CoverageRunId) {
    [Console]::Error.WriteLine(
        "[invoke-pytest] -CoverageRunId is only valid together with -Route FullCoverage (received -Route $Route)."
    )
    exit 2
}

$repositoryRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $PSScriptRoot 'project-tool-environment.ps1')

function Get-CoverageArtifactRoot {
    <#
    .SYNOPSIS
      The one coverage artifact root, derived from the same repository-owned
      runtime-root configuration every other managed path uses.
    .DESCRIPTION
      Deliberately NOT a caller parameter. It is also
      not one of the seven managed leaves: coverage evidence outlives a single
      tool invocation, so it must not be swept with the per-run leaves.
    #>
    param(
        [Parameter(Mandatory)]
        [string]$RepositoryRoot,

        [string]$RuntimeRoot
    )

    $root = Get-ProjectRuntimeRoot -RepositoryRoot $RepositoryRoot -RuntimeRoot $RuntimeRoot
    return (Join-Path $root 'coverage')
}

function Get-ProjectParentProcessId {
    <#
    .SYNOPSIS
      Resolve the actual OS parent process ID of $ProcessId, or $null when it
      cannot be determined.

    .DESCRIPTION
      Used to bind a coverage run descriptor's ownerProcessId to the process
      that actually invoked this launcher, not merely to any process that
      happens to still be alive under that recorded PID. A live-but-unrelated
      process reusing (or forging) a run ID's descriptor must not pass as an
      authorized invocation just because *some* process with that PID exists.
    #>
    param(
        [Parameter(Mandatory)]
        [int]$ProcessId
    )

    try {
        $process = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction Stop
    } catch {
        return $null
    }
    if (-not $process -or -not $process.ParentProcessId) {
        return $null
    }
    return [int]$process.ParentProcessId
}

function Assert-CoverageStagingDirectory {
    <#
    .SYNOPSIS
      Fail closed on the derived staging directory, deciding on its resolved
      real path rather than its spelling. Returns the resolved path.

    .DESCRIPTION
      The directory must hold exactly one entry, run-descriptor.json: this
      run is its first writer.

      This function performs the actual I/O (existence check, Win32 real-path
      resolution, directory listing, descriptor read) every time it is
      called. Callers that need the derived path merely for composing an
      argument string before validation is possible (e.g. before the pytest
      lock is held) MUST derive it with a plain Join-Path instead of calling
      this function early.
    #>
    param(
        [Parameter(Mandatory)]
        [string]$ArtifactRoot,

        [Parameter(Mandatory)]
        [string]$RunId
    )

    foreach ($candidate in @($ArtifactRoot, (Join-Path $ArtifactRoot $RunId))) {
        $reason = Get-ProjectRuntimeRootRejectionReason -RuntimeRoot $candidate
        if ($reason) {
            [Console]::Error.WriteLine(
                "[invoke-pytest] Unsafe coverage artifact path, $($reason): $candidate"
            )
            exit 18
        }
    }

    $staging = Join-Path $ArtifactRoot $RunId
    if (-not (Test-Path -LiteralPath $staging -PathType Container)) {
        [Console]::Error.WriteLine(
            "[invoke-pytest] Coverage staging directory does not exist: $staging"
        )
        exit 19
    }

    # Resolve both sides and re-check containment: a reparse point inside the
    # artifact root can send an otherwise well-formed path anywhere, and the
    # spelling above would still look correct.
    $realRoot = Resolve-ProjectFinalPathName -Path $ArtifactRoot
    $realStaging = Resolve-ProjectFinalPathName -Path $staging
    if (-not $realRoot.Path -or -not $realStaging.Path) {
        [Console]::Error.WriteLine(
            "[invoke-pytest] Cannot resolve the coverage artifact path (Win32 error $($realRoot.ErrorCode)/$($realStaging.ErrorCode)): $staging"
        )
        exit 18
    }
    $expected = Join-Path $realRoot.Path $RunId
    if ($realStaging.Path -ne $expected) {
        [Console]::Error.WriteLine(
            "[invoke-pytest] Coverage staging directory escapes the artifact root: $($realStaging.Path) (expected $expected)"
        )
        exit 18
    }
    $realStaging = $realStaging.Path

    $entries = @(Get-ChildItem -LiteralPath $realStaging -Force)
    if ($entries.Count -ne 1 -or $entries[0].Name -ne 'run-descriptor.json') {
        [Console]::Error.WriteLine(
            "[invoke-pytest] Coverage staging directory must contain only run-descriptor.json: $realStaging"
        )
        exit 19
    }
    $descriptorPath = $entries[0].FullName

    try {
        $descriptor = Get-Content -LiteralPath $descriptorPath -Raw | ConvertFrom-Json
    } catch {
        [Console]::Error.WriteLine(
            "[invoke-pytest] Unreadable coverage run descriptor: $descriptorPath"
        )
        exit 19
    }

    if ($descriptor.runId -ne $RunId -or $descriptor.leaseNamespace -ne $RunId) {
        [Console]::Error.WriteLine(
            "[invoke-pytest] Coverage run descriptor identity does not match the invocation: $realStaging"
        )
        exit 19
    }
    if (-not (Get-Process -Id $descriptor.ownerProcessId -ErrorAction SilentlyContinue)) {
        [Console]::Error.WriteLine(
            "[invoke-pytest] Coverage run descriptor names a dead owner process ($($descriptor.ownerProcessId)): $realStaging"
        )
        exit 19
    }

    # A live PID alone is not enough: descriptor.ownerProcessId must identify
    # the actual OS parent of THIS invocation (the process that spawned this
    # launcher), not merely some unrelated process that happens to be alive
    # under a reused or forged PID. Without this, two launchers racing to
    # validate the same run ID could both pass this check, letting a queued
    # invocation overwrite the first run's coverage files.
    $actualParentProcessId = Get-ProjectParentProcessId -ProcessId $PID
    if (-not $actualParentProcessId -or $descriptor.ownerProcessId -ne $actualParentProcessId) {
        [Console]::Error.WriteLine(
            "[invoke-pytest] Coverage run descriptor owner ($($descriptor.ownerProcessId)) does not match this invocation's actual parent process ($actualParentProcessId): $realStaging"
        )
        exit 19
    }

    return $realStaging
}

# The checks run inside the project pytest lock, immediately before pytest
# launches, so no other launcher invocation fits between them and the run they
# guard. Paths derived earlier with Join-Path only assemble arguments.
$coveragePreLaunchValidation = $null
if ($Route -eq 'FullCoverage') {
    $capturedArtifactRoot = Get-CoverageArtifactRoot -RepositoryRoot $repositoryRoot -RuntimeRoot $RuntimeRoot
    $capturedRunId = $CoverageRunId
    $coveragePreLaunchValidation = {
        [void](Assert-CoverageStagingDirectory `
            -ArtifactRoot $capturedArtifactRoot `
            -RunId $capturedRunId)
    }.GetNewClosure()
}

# Exact accepted argument vectors. The documented route contracts depend on
# every element staying as it is.
$pytestArguments = switch ($Route) {
    'Targeted' { @('-q') + $Target }
    'Quick' { @('-n', '3', '--dist=load', '-q', '-m', 'not slow and not release', 'tests') }
    'Full' { @('-n', '3', '--dist=load', '-q', 'tests') }
    'FullSequential' { @('-n', '0', '-q', 'tests') }
    # Byte-for-byte the Full vector; the coverage options are appended below.
    'FullCoverage' { @('-n', '3', '--dist=load', '-q', 'tests') }
}

$coverageStagingDirectory = $null
if ($Route -eq 'FullCoverage') {
    $coverageStagingDirectory = Join-Path `
        (Get-CoverageArtifactRoot -RepositoryRoot $repositoryRoot -RuntimeRoot $RuntimeRoot) `
        $CoverageRunId

    $pytestArguments += @(
        '--cov=src'
        '--cov-branch'
        '--cov-context=test'
        '--cov-report=term-missing'
        "--cov-report=xml:$(Join-Path $coverageStagingDirectory 'coverage.xml')"
        "--junitxml=$(Join-Path $coverageStagingDirectory 'junit.xml')"
    )
}

if ($RuntimeRoot) {
    # Every other managed path follows an environment variable the helper
    # sets, but pytest's basetemp comes from the static repo-relative addopts
    # in pyproject.toml. Without this argument an explicit -RuntimeRoot --
    # whose only reason to exist is a repository volume that is unsuitable --
    # would move six leaves and leave the largest writer of the seven behind,
    # silently. Appended only under the override, so the four canonical route
    # vectors above stay byte-for-byte identical and the tracked addopts
    # keeps governing any pytest run started outside this launcher.
    $overrideRoot = Get-ProjectRuntimeRoot -RepositoryRoot $repositoryRoot -RuntimeRoot $RuntimeRoot
    $overrideLeaves = Get-ProjectRuntimeLeaves -RuntimeRoot $overrideRoot
    $pytestArguments += "--basetemp=$($overrideLeaves['pytest'])"
}

# Byte-identical to every other route: pytest-cov and coverage.py are locked
# development dependencies, not an `--with` overlay. An overlay would put the
# child in an ephemeral environment whose VIRTUAL_ENV does not match the
# project's, and uv's warning about that mismatch lands in output other tools
# parse -- measured during qualification, where it broke two release-installer
# tests that pass under this route.
$uvArguments = @('run', '--locked', '--exact', 'pytest') + $pytestArguments

$previousCoverageFile = $env:COVERAGE_FILE
if ($coverageStagingDirectory) {
    # coverage.py writes its data file next to COVERAGE_FILE, and each xdist
    # worker writes its own suffixed sibling. Without this they would land in
    # the repository root and show up in git status.
    $env:COVERAGE_FILE = Join-Path $coverageStagingDirectory '.coverage'
}
try {
    $result = Invoke-InProjectToolEnvironment `
        -RepositoryRoot $repositoryRoot `
        -RuntimeRoot $RuntimeRoot `
        -ChildFilePath 'uv' `
        -ChildArgumentList $uvArguments `
        -PreLaunchValidation $coveragePreLaunchValidation
} finally {
    $env:COVERAGE_FILE = $previousCoverageFile
}

exit $result.ExitCode
