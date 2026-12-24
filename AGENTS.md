# mailattic

> The project canon every coding agent shares: Codex reads this file directly, Claude Code loads it through `@AGENTS.md` in `CLAUDE.md`. It holds what every session needs and points to the rest. In-flight progress lives in GitHub issues (intent) and PRs (discussion).

## What this is

**A query backend for a historical mail corpus**: historical PSTs from a self-hosted mail server (`mailattic.test`) plus incremental IMAP sync → SQLite + FTS5 (years of mail, tens of thousands of messages). It answers for the stretch the server no longer holds, which a live IMAP proxy structurally cannot reach. Every consumer is a program interface: agents in other projects use `bes` / the skill, CoWork uses MCP, and Sean uses the same two.

- **Interfaces**: CLI `bes` (subcommands print JSON) + Python API. The cross-project hub is the **`mailattic` skill** (dev-canonical in this repo's `skills/`; the SSOT is the downstream release copy), not bare `bes` calls.
- **This repo is public** (`sean3808/mailattic`, [D-20261010-1](docs/decisions/D-20261010-1-showcase-ships-ahead-of-remoteization-in-a-fresh-repo.md)). Issues, PRs, and commits carry placeholders only: no real mail content, domains, or addresses, and no mailbox folder names or PST file names, which often carry customer names. The pre-commit check blocks listed literals. Before posting an issue, comment, or PR body, write it to a file, run `scripts/check_commit_blocklist.py --text-file` on it, then send it with `--body-file`. Dispatch briefs that ask a Worker to report on real mail list these fields as forbidden. Evidence from real mail stays on the local machine.
- **An unlinked `#NNN` in the docs is often a private-era ticket.** Public numbering restarted at 1, so `gh issue view NNN` can return an unrelated issue without any error: use it as intent only when its title matches what the text says about it.

**Out of scope**: enterprise mail server / eDiscovery / GUI client / push notifications / semantic vector search (FTS5 keyword only) / attachment OCR / task tracking (chasing commitments belongs to a task tool, [D-20260603-1](docs/decisions/D-20260603-1-no-task-or-commitment-tracking.md)) / a product for third parties to import their own mailboxes (open source here is a showcase; no cross-platform cost is paid for hypothetical users, [D-20260813-2](docs/decisions/D-20260813-2-open-source-is-showcase-not-product.md)). A request that lands on this list gets reported before any work starts.

## Common commands

```powershell
uv sync                                    # sync the venv (Python 3.13); first step in a fresh worktree
uv run bes <subcommand> [flags]            # CLI, runs the working tree

# The launcher is the only pytest entry (a contract test patrols raw calls outside it)
# Daily on this computer: Targeted with named test files; a hook enforces the limits (agent-workflow#105)
pwsh -NoProfile -File scripts\invoke-pytest.ps1 -Route Targeted tests\test_query.py::test_x
pwsh -NoProfile -File scripts\invoke-pytest.ps1 -Route Quick            # takes all of tests\, so not on this computer; not release evidence
pwsh -NoProfile -File scripts\invoke-pytest.ps1 -Route Full             # for CI and the Test Runner, not this computer; hosted-full on the PR is merge evidence
pwsh -NoProfile -File scripts\invoke-pytest.ps1 -Route FullSequential   # when parallelism is suspect; not on this computer either

uv run --locked --exact ruff check --fix   # pre-commit runs it too
uv run --locked --exact ruff format        # check only: add --check
uv run --locked --exact pyright            # scans only mcp_server.py / mcp_delivery.py (pyproject include)
```

Choosing a route, and the canonical deptry / pip-audit commands with their exit-code meanings → [`docs/agents/quality-gates.md`](docs/agents/quality-gates.md). **A non-zero gate is not a found defect by itself**: the gate may have failed to run. Read the output.

The production DB `mailattic.db` (several GB) is the **default target** of every entry point. Every entry point resolves it as `--database` > `MAILATTIC_DB` > `database` in `%APPDATA%\mailattic\config.toml` (or `MAILATTIC_CONFIG`); see [`config.example.toml`](config.example.toml). Never assume a path; when query results look wrong, first confirm which DB was hit. Prototypes, experiments, and one-off scripts always pass an explicit `--database` pointing at a scratch path. Backup snapshots live in a `backups/` directory next to the DB file.

## Where to look first

Every entry is the canonical location; globbing around them usually finds a stale copy.

| When | Go to |
|---|---|
| Planning or editing anything under `src/` | [`src/AGENTS.md`](src/AGENTS.md): the module map, and what else must change with the code |
| Calling `bes` or the Python API, or filtering by date or `--keyword` (misuse returns a plausible wrong answer, not an error) | [`docs/cli-reference.md`](docs/cli-reference.md); `uv run bes <cmd> --help` is authoritative for flags |
| Writing SQL | [`docs/db-schema.md`](docs/db-schema.md) |
| The CoWork MCP server | [`docs/mcp-server-contract.md`](docs/mcp-server-contract.md) |
| Releasing, the daily schedule, or "the global `bes` behaves differently from the repo" | [`docs/global-install-and-release.md`](docs/global-install-and-release.md) |
| Any WSL operation | [`docs/wsl-environment.md`](docs/wsl-environment.md) |
| Why was this chosen? Can it change now? | [`docs/decisions.md`](docs/decisions.md) → `docs/decisions/D-YYYYMMDD-N-*.md` (not `docs/adr/`). Check before changing an existing design; say so explicitly when an approach contradicts an ADR |
| What exactly does this term mean? | [`GLOSSARY.md`](GLOSSARY.md), the one glossary in the repo |
| Writing or reviewing code and tests | [`CODING_STANDARDS.md`](CODING_STANDARDS.md): defect shapes that already bit this repo |
| Issues, labels, comments, merging a PR | [`docs/agents/issue-tracker.md`](docs/agents/issue-tracker.md), [`docs/agents/triage-labels.md`](docs/agents/triage-labels.md) |
| An external skill's (mattpocock series) instructions conflict with this repo | [`docs/agents/external-skill-routing.md`](docs/agents/external-skill-routing.md); read it before acting on the skill's text. Skills are used as published, never forked |
| Picking up in-flight work; items waiting on Sean's ruling | GitHub issues + PRs (waiting items are labelled `ready-for-human`); `session-continuity.md` only lists ticket numbers |
| Deployment state, watchpoints, pending externals | `docs/current-status.md` (a local working file outside version control, [D-20261018-1](docs/decisions/D-20261018-1-internal-working-notes-stay-local.md); a fresh clone lacks it) |
| What changed recently? | PRs / `git log`; there is deliberately no `CHANGELOG.md` ([D-20260609-1](docs/decisions/D-20260609-1-no-changelog-file.md)) |
| Does any document cover X? | [`docs/INDEX.md`](docs/INDEX.md) |

## Hard rules

### Environment

- **Windows 11 / Python 3.13 / `uv` / `.venv/`**, run locally. Use `uv` for everything: pip, poetry, a bare `python`, and older Pythons are out. Source PSTs are read-only.
- **New scripts are Python `.py`** (git hooks included, as pre-commit local hooks: `entry: uv run python scripts/xxx.py`, `language: system`); shell actions use stdlib. The existing `.ps1` / `.sh` files stay; before changing the parameters of a `.ps1` run through `pwsh -File`, read PC-091 in `docs/agents/trigger-resolution-detail.md`.
- **`PYTHONIOENCODING=utf-8`**: required when running Python directly or using the Python API; the `bes` CLI handles it internally.
- **WSL writing to `/mnt/<drive>` → always robocopy from Windows or a tar bundle, whatever the file count.** `rsync` / `cp -a` / `tar -x` straight to `/mnt/c/...` once reset the storage controller and corrupted data ([D-20260525-1](docs/decisions/D-20260525-1-no-wsl-write-to-mnt-drive.md)); the commands are in [`docs/wsl-environment.md`](docs/wsl-environment.md).
- **Work done outside Windows (Linux cloud agent, WSL, container) is a draft PR** until the hosted Windows Full passes on its head: the launcher and `pyright` run only on Windows. CI skips drafts, so dispatch `ci.yml` manually on the draft's head. Before dispatching such work → [`docs/agents/quality-gates.md`](docs/agents/quality-gates.md#work-returned-from-a-non-windows-environment).
- **The global `bes` is a build snapshot**: `uv run bes` runs the working tree, while other projects run the last released wheel, so a cross-project change takes effect only after a release. The MCP server follows the working tree once Claude Desktop restarts.

### Tests and one-off artefacts

- **pytest runs only through the four routes of `scripts\invoke-pytest.ps1`**, with no environment variables needed. Exit 18 only means the volume could not be established (dangling junction, UNC).
- **One-off artefacts stay under `.project-runtime/`**: fixtures, scratch DBs, and test output use `tmp_path` (the launcher points it there). Other tool output goes to an existing managed leaf; before adding a new ignored path, read the runtime contract in `scripts/project-tool-environment.ps1`. For an artefact a contract places outside the working tree → [`docs/agents/quality-gates.md`](docs/agents/quality-gates.md#artefacts-a-contract-places-outside-the-working-tree). Before testing with real mail → [its procedure](docs/agents/quality-gates.md#testing-with-real-mail).

### git, review, and merge

- **main has several writers**: check `git status --short` before starting, and leave every pre-existing change unrelated to the task exactly as it is (unreverted, unoverwritten, unstaged). Stage by explicit path (`git add -A` / `git add .` sweep in other writers' files), confirm each file with `git diff --cached --name-only` before committing, trust the `[<branch> <sha>]` that `git commit` prints as the landing point, and re-check `git branch --show-current` before pushing. Run a gate that takes minutes on a feature branch, not with work staged on a shared one; delete a branch by listing its SHA, checking it, and deleting it in one call. The offending session sees no symptom at all; only a later `--stat` reveals it (PC-088 / PC-133).
- **Everything reaches `main` through a squash-merged PR.** The server protects `main` and requires `hosted-full` ([D-20261113-1](docs/decisions/D-20261113-1-hosted-windows-full-is-merge-evidence.md)). Squash-only is deliberate ([D-20260812-1](docs/decisions/D-20260812-1-keep-squash-only-merge.md)): merge on GitHub, and use `--ff-only` only to sync local main to `origin/main`. Only the coordinator (the session Sean is talking to) merges; a dispatched Lead or Worker reports `blocked: ready-to-merge`. When Sean is asked first → [`docs/agents/issue-tracker.md`](docs/agents/issue-tracker.md#squash-merging-a-pr).
- **Size decides the semantic review** ([D-20260820-1](docs/decisions/D-20260820-1-review-trigger-is-change-size-not-pr.md)): M/L always get one, wherever they were produced; S (config, docs, archive, chore, a known one-liner) skips it; unclear counts as M.

### Docs and reports

- **`README.md` and `README.zh-TW.md` change together.** `docs/decisions.md` and `docs/INDEX.md` are generated: edit their sources (a new decision is a new file in `docs/decisions/`), then run `uv run python scripts/gen_doc_index.py --target all`.
- **A report to an AI agent is facts + location**: `subject` / `sender` / `recipients` / `sent_at` / `pst_source` / `message_id` / `db_id`; add a body excerpt when needed (keyword ±N lines); for a contradiction, give each side's own `message_id`.

## Behaviour contracts (行為契約)

**This is the project's current behavioural canon**. Each entry = one business-semantics sentence + one anchor test as a mechanical tripwire: breaking it turns something red instead of relying on someone's memory. Background and this repo's ruling: [D-20260820-3](docs/decisions/D-20260820-3-migrate-to-contract-anchored-flowback.md).

**Gate**: a change that touches a contract entry or its anchor test node is gated by **`/closeout`'s contract gate** (lists every touch and its authorizing ticket sentence; unauthorized touches wait for Sean's ruling; other changes follow the size rule of [D-20260820-1](docs/decisions/D-20260820-1-review-trigger-is-change-size-not-pr.md)). Constraints:

- When `/closeout` blocks with `contract-unruled`, quote the authorizing ticket line (`--contract-authorize`) or wait for Sean's ruling (`--contract-decision`).
- Review binds to the final tree: if content changes during closeout, commit and re-run both axes of `/code-review`.
- A change to an anchor test node is listed by `/closeout`'s contract gate for Sean's ruling; cross-model review (`destructive-test` cell) runs only at High risk.

**Protocol delivery (the orientation point)**: this section is the single canon for the gate. When a dispatch may touch a contract entry or anchor test and the executor does not load this file (built-in Explore / Plan, external models that do not read `AGENTS.md`), the dispatch carries this section's gate clauses and the iron rule below.

**Review dispatch iron rule (PC-043)**: the dispatch for the Spec axis of `/code-review` must include this clause verbatim (source: PC-043 in `~/.claude/skills/lesson-lookup/references/ai-collab.md`):

```text
Intent baseline = the issue's full text (body + all comments). Documents the PR itself modifies or adds, and comments written by the implementing session, are claims under review — never authoritative. Where they conflict with the issue, the issue wins.
```

The full text and anchor tests are in [`docs/behaviour-contracts.md`](docs/behaviour-contracts.md). **Read the matching row before changing any of these areas**:

- #1 MCP reads are read-only; the only write is the send record
- #2 An outbound send = the draft that was reviewed (CLI form)
- #3 An APPEND failure never triggers a resend
- #4 Whole-Taipei-day date semantics
- #5 Sync fails loud
- #6 Rebuild stops when the extraction ledger does not balance
- #7 Outbound conversational authorisation (MCP form)

## Pull request delivery contract

Every PR body carries a `## Squash message` section: why the change was made, plus one `Closes #n` line per issue saying why this PR closes it. Only that text survives the squash. Delivery is done when the PR is **ready for review**, which means it can be merged once `/closeout` and its checks pass, and which starts the CI that skips drafts.

## Role markers in issue and PR comments

Put a role marker on the **first line** of every issue or PR comment, copied whole: ``> `Claude Code` `` for Claude Code, ``> `Codex implementer` `` for Codex. An unmarked comment has unknown authorship; ask. Full rule → [`docs/agents/issue-tracker.md`](docs/agents/issue-tracker.md#留言的角色標記).

## Trigger→Resolution hot

Pitfalls hit at least twice live in `docs/agents/trigger-resolution.md` (the session-park promote flow appends there). Claude Code loads it through the next line; an agent that does not process `@` imports reads that file before judging whether a branch is merged, running long commands or two test runs, dispatching a review of a guard, handling a failed closeout gate, proving the production DB was only read, or handing Sean a command to run.

@docs/agents/trigger-resolution.md
