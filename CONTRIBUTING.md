# Contributing to mailattic

Thank you for your interest in contributing to mailattic. This project keeps its rules in canonical documents rather than duplicating them, so the sections below link directly to where each rule lives.

## Environment setup

- **Platform**: Windows 11, Python 3.13.14 or a later 3.13 release, and [`uv`](https://docs.astral.sh/uv/) (see [Quick start](README.md#quick-start) and [Common commands](AGENTS.md#common-commands)).
- Install dependencies with `uv sync --locked`.
- Install commit hooks with `uv run --locked --exact pre-commit install` (see [Commit-time preconditions](docs/agents/quality-gates.md#commit-time-preconditions)).

## Quality gates

Always run tests through the canonical launcher rather than invoking `pytest` directly:

```powershell
pwsh -NoProfile -File scripts\invoke-pytest.ps1 -Route Quick
pwsh -NoProfile -File scripts\invoke-pytest.ps1 -Route Targeted tests\test_query.py::test_x
```

The full suite is not one of the local commands: the `hosted-full` job runs it on the pull request once the pull request is ready for review. See [Where the full suite runs](docs/agents/quality-gates.md#where-the-full-suite-runs).

Run the static checks before pushing:

```powershell
uv run --locked --exact ruff check .
uv run --locked --exact ruff format --check .
uv run --locked --exact deptry src
uv run --locked --exact pyright --pythonpath .venv/Scripts/python.exe --warnings
```

See [Agent quality gates](docs/agents/quality-gates.md) for route selection and exit-code semantics, and [Coding standards](CODING_STANDARDS.md) for codebase invariants and review expectations.

## Pull request body contract

Every non-draft pull request from a human or agent must satisfy the structure checked by [`scripts/check_pr_contract.py`](scripts/check_pr_contract.py), using [`.github/pull_request_template.md`](.github/pull_request_template.md):

- Include a `## Squash message` heading.
- Inside the squash message, explain **why** the change is needed and include a `Closes #<issue>` line for each issue the PR closes, explaining why it closes it.
- Mark the pull request **Ready for review** when it is ready for CI and review.

See [Pull request delivery contract](AGENTS.md#pull-request-delivery-contract) for the full specification.

## Commit messages and merge policy

- Use conventional commits (`<type>(<scope>): <subject>`).
- `main` accepts squash merges only, so the `## Squash message` section in your PR body becomes the surviving commit message in Git history.

## Keeping documentation in sync

- [`README.md`](README.md) (English) and [`README.zh-TW.md`](README.zh-TW.md) (Traditional Chinese) are updated together with the same sections and badges.
- Renaming files or headings is checked across all tracked Markdown by `tests/test_markdown_pointers.py`.

## Privacy and fictional data

Never include real mail content, email addresses, domains, mailbox folder names, PST filenames, or credentials in issues, pull requests, commits, or test fixtures. Use placeholder data only (for example `user@mailattic.test` or `alice@example.com`).

Note that the `check-commit-blocklist` pre-commit hook requires the maintainer's local private blocklist file, so the maintainer re-scans external pull requests before merging.

## Code of Conduct and security

- Please follow our [Code of Conduct](CODE_OF_CONDUCT.md).
- To report a security vulnerability, follow [SECURITY.md](SECURITY.md).
