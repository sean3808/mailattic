# The label `bes --version` prints, computed by the install scripts before they
# build (hatch_build.py writes it into the wheel). Dot-source this file.

function Get-BesBuildLabel {
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,
        [string]$Tag
    )

    # release.ps1 passes its tag: it installs before the tag exists.
    if ($Tag) {
        return $Tag
    }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        return 'unreleased (commit unknown)'
    }
    $commit = git -C $RepoRoot rev-parse --short=12 HEAD 2>$null
    if ($LASTEXITCODE -ne 0) {
        return 'unreleased (commit unknown)'
    }
    $changes = git -C $RepoRoot status --porcelain --untracked-files=all
    if ($LASTEXITCODE -ne 0) {
        return "unreleased (commit $commit, changes unknown)"
    }
    if ($changes) {
        return "unreleased (commit $commit, uncommitted changes)"
    }
    $releaseTag = git -C $RepoRoot tag --points-at HEAD --list 'bes-v*' --sort=-version:refname |
        Select-Object -First 1
    if ($releaseTag) {
        return $releaseTag
    }
    return "unreleased (commit $commit)"
}
