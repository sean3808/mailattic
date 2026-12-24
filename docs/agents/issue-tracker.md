<!-- mattpocock-skills template: v1.3.2 -->
# Issue tracker: GitHub

Issues and specs for this repo live as GitHub issues in `sean3808/mailattic`. Use the `gh` CLI for all operations.

## Conventions

- **Check before sending** (this repo is public): write every issue, comment, or PR body to a file, run `uv run python scripts/check_commit_blocklist.py --text-file <file>`, and send that file with `--body-file` only after it exits 0. A `--title` is sent too: put it in a file and pass it as a second `--text-file`.
- **Create an issue**: `gh issue create --title "..." --body-file <file>`.
- **Read an issue**: `gh issue view <number> --json number,title,body,labels,comments`.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Comment on an issue**: `gh issue comment <number> --body-file <file>`
- **Apply / remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- **Make a sub-issue**: `gh issue create --parent <parent> ...` or `gh issue edit <parent> --add-sub-issue <child>` (gh 2.94+). On older versions, use `gh api --method POST repos/<owner>/<repo>/issues/<parent>/sub_issues -F sub_issue_id=<child-db-id>` with the child's numeric database ID. If unavailable, put `Part of #<parent>` at the top of the child body.
- **Blocking**: use native issue dependencies: `gh issue create --blocked-by <n>,<n> ...` or `gh issue edit <child> --add-blocked-by <blocker>` (gh 2.94+). On older versions, use `gh api --method POST repos/<owner>/<repo>/issues/<child>/dependencies/blocked_by -F issue_id=<blocker-db-id>`; get the numeric database ID with `gh api repos/<owner>/<repo>/issues/<n> --jq .id`, not the issue number or node ID. If unavailable, put `Blocked by: #<n>, #<n>` at the top of the child body. All blockers must be closed before starting.
- **Count open blockers**: `gh api repos/<owner>/<repo>/issues/<n> --jq .issue_dependencies_summary.blocked_by` counts open blockers only. Alternatively, `gh issue view <n> --json blockedBy --jq '[.blockedBy.nodes[] | select(.state == "OPEN")] | length'` filters out closed blockers to give the same count.
- **Close**: post the explanation with `gh issue comment <number> --body-file <file>`, including the role marker below, then `gh issue close <number>`. On an already-closed issue, `gh issue close --comment` can drop the comment while exiting successfully.

Infer the repo from `git remote -v` — `gh` does this automatically when run inside a clone. Always create issues with `--repo sean3808/mailattic`; never file in the upstream skills repo.

## What an issue is in this repo

The issue is where intent lives, from first report through to done: what to do, why, and what counts as finished. Its full text, comments included, is the intent baseline for `/code-review`'s Spec axis and `/closeout`'s contract gate — so read the comments, not just the body.

An issue is not the behavioral canon. What the system must do lives in `docs/behaviour-contracts.md` plus the code.

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as feature requests; `/triage` reads this flag.)_

When set to `yes`, PRs run through the same labels and states as issues, using the `gh pr` equivalents:

- **Read a PR**: `gh pr view <number>`, then `gh pr view <number> --comments` (off a TTY, comments alone omit the body), and `gh pr diff <number>` for the diff.
- **List external PRs for triage**: `gh api --paginate 'repos/{owner}/{repo}/pulls?state=open' --jq '.[] | select(.author_association | IN("OWNER","MEMBER","COLLABORATOR") | not) | {number, title, author: .user.login, author_association, labels: [.labels[].name]}'`.
- **Comment / label / close**: `gh pr comment`, `gh pr edit --add-label`/`--remove-label`, `gh pr close`.

GitHub shares one number space across issues and PRs, so a bare `#42` may be either — resolve with `gh pr view 42` and fall back to `gh issue view 42`.

## Squash-merging a PR

Once `/closeout` passes and every check on the PR is green (`hosted-full` and `PR Contract` included), the coordinator squash-merges it without asking Sean, then reports the squash message and the PR link. The coordinator is the session Sean is talking to; a dispatched Lead or Worker never merges and reports `blocked: ready-to-merge` instead. Ask Sean first, showing the final squash message, in three cases: the PR touches a behaviour contract entry or an anchor test; `/closeout` reports something that needs his ruling (`contract-unruled` included); or it is a Dependabot PR (below).

Supply the intended squash message explicitly: use `gh pr merge --squash --subject <subject> --body-file <file>`, with the file containing only the body of the `## Squash message` section (per `AGENTS.md > Pull request delivery contract`). Without `--body`, GitHub uses the PR title and entire PR body for the squash commit, including sections outside that message.

## Merging Dependabot PRs

Dependabot PRs are **not** exempted from `.github/workflows/pr-contract.yml` and auto-merge is **not** configured; merging one always requires Sean's authorization.

Because `scripts/check_pr_contract.py` unconditionally requires both `## Squash message` and a `Closes #<n>` line, Dependabot's generated PR body starts red on `PR Contract`. Before asking Sean to authorize the merge:

1. Open a tracking issue for the dependency update (`gh issue create ...`) or find an existing tracking issue for it.
2. Edit the PR body (`gh pr edit <number> --body-file <file>`) to append `## Squash message` with the update rationale and `Closes #<that issue>` (per `AGENTS.md > Pull request delivery contract`). Editing the PR body triggers the `edited` event and re-runs `PR Contract`.
3. Wait for `PR Contract` and `hosted-full` to turn green, then present the PR and squash message to Sean to authorize the merge.

## When a skill says "publish to the issue tracker"

Create a GitHub issue.

## When a skill says "fetch the relevant ticket"

Read it as in **Read an issue** above.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

- **Map**: a single issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body. `gh issue create --label wayfinder:map`.
- **Child ticket**: link the issue to the map as a GitHub sub-issue using **Make a sub-issue** above. Where sub-issues aren't enabled, add the child to a task list in the map body and put `Part of #<map>` at the top of the child body. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: use **Blocking** and **Count open blockers** above.
- **Frontier query**: list the map's open children (`gh issue list --state open`, scoped to the map's sub-issues / task list), drop any with an open blocker (see **Count open blockers** above, or check for an open issue in the `Blocked by` line) or an assignee; first in map order wins.
- **Claim**: `gh issue edit <n> --add-assignee @me` — the session's first write.
- **Resolve**: `gh issue comment <n> --body-file <file>`, then `gh issue close <n>`, then append a context pointer (gist + link) to the map's Decisions-so-far.

## 留言的角色標記

在 issue 或 PR 留言的**第一行**放角色標記。`gh` 的作者欄對所有寫入方都顯示 `sean3808`（token owner，不是作者），讀的人分不出是誰寫的，就得花一輪回頭問。三個寫入方，整行照抄：

```text
> `Claude Code`
> `Codex implementer`
> Sean
```

三條必要條件（字串可以再議，這三條不行）：

1. **固定在第一行** —— 人與 agent 都能不讀內文就認出。
2. **三個寫入方各有唯一字串**，尤其 `Codex implementer` —— 它最容易被誤認成 Sean。
3. **不依賴 `gh` 的 author 欄**。那欄永遠是 token owner，靠它區分的方案都是假的。

**未標記的留言 = 歸屬不明、要問**：兩個 agent 寫入方一律必標，Sean 是自願標。

**「誰寫的」與「誰決定」分開記**：角色標記只答前者；決策歸屬寫在標題（`## 拍板：走 (A)（2026-08-11，Sean）`）。Codex 寫下 Sean 的裁決時，標記寫 `Codex implementer`、標題寫 Sean。既有 comment 保持原樣 —— 歷史歸屬只有當事 session 知道，事後補等於猜。
