# External Skill Routing

External skill packs (currently `mattpocock/skills`, installed with `npx skills`) assume repo conventions this project does
differently. **They are not forked.** The upstream copies stay unmodified; every deviation is
declared here instead.

They reach this repo through two independent surfaces, and a rule only holds where it is written:

| Surface | Loaded from | Routing entry point |
|---|---|---|
| Claude Code | `~/.claude/skills/` (links into `~/.agents/skills/`, the user-level `npx skills` install) | `CLAUDE.md` (`@AGENTS.md`) → this file |
| Codex | `.agents/skills/` (managed by `npx skills`, gitignored; `skills-lock.json` is the reproducible source) | `AGENTS.md` → this file |

Never hand-edit either location — a `skills` update or reinstall overwrites it. That includes
`agents/openai.yaml` policy files inside `.agents/skills/<skill>/`: they live in an ignored, tool-managed
directory, so they are not a durable place to put a guard. To stop Codex reaching a skill at all,
uninstall it (`npx skills remove <skill>`) — the removal lands in `skills-lock.json`, which is tracked.

Human-only skills are marked twice, once per surface, because neither surface reads the other's marker:
`disable-model-invocation: true` in `SKILL.md` for Claude Code, and `policy.allow_implicit_invocation:
false` in `agents/openai.yaml` for Codex (Codex ignores unknown frontmatter keys). Upstream ships both
and they currently agree 1:1 — verified against the installed copies, no mismatches.

**So the risk here is drift, not absence.** Upstream has already had one: `writing-for-agents` was
made model-invoked and its `SKILL.md` updated, but its `openai.yaml` was moved without editing, so the
skill silently disappeared from Codex's available-skills list (mattpocock/skills#748). Nothing errors —
a skill just stops being offered on one surface. If a skill behaves differently under Claude Code and
Codex, compare those two files before assuming anything about this repo.

Still open upstream: Codex's own installer rejects `disable-model-invocation` as an unsupported
frontmatter key, so these skills fail its native validation even though `npx skills add` installs them
fine (mattpocock/skills#360).

## When a skill's instruction conflicts with this repo

| The skill says | Do this instead |
|---|---|
| Write ADRs to `docs/adr/` | Write them to `docs/decisions/`; see [domain.md](domain.md). The glossary does not deviate: repo root `GLOSSARY.md` is the one glossary |
| Multiple contexts via `GLOSSARY-MAP.md` | Not applicable. This repo has one business language. Ignore that section rather than growing into it |
| Invoke pytest directly, with or without coverage instrumentation | `scripts\invoke-pytest.ps1` is the only entry point. See `AGENTS.md` and [quality-gates.md](quality-gates.md). A contract test patrols every tracked file for the raw command and coverage-flag literals, so do not spell them out here either |
| Point a prototype or scratch run at "a scratch DB" | Pass an explicit `--database` to a temp path. **Never let it resolve the default**: the default target, resolved via `--database`, `MAILATTIC_DB`, then config, *is* the multi-GB production DB ([how it resolves](../../AGENTS.md#common-commands)) |
| Save research / investigation notes "where the repo keeps such notes" | `.subagent-output/` (gitignored) |
| Run `/setup-matt-pocock-skills` first | Not needed to proceed: the three files it generates (`issue-tracker.md`, `triage-labels.md`, `domain.md`) are already here and hand-tuned, so read those and carry on. It is installed on both surfaces and human-only on both, so running it is Sean's call. When he does, it starts from upstream seed templates (e.g. `docs/adr/`, and its domain-docs section writes without asking) — merge its output into the hand-tuned files and keep this repo's deviations (`docs/decisions/`, the label set in `triage-labels.md`) |
| Write the PR body from the `pr` template (Summary / Evidence / Merge Danger) | Follow the `pr` skill for the body, and add a `## Squash message` section to it. `AGENTS.md > Pull request delivery contract` requires that heading with the why and one `Closes #n` per issue — this repo is squash-only, so that section is the only part of the PR that survives into `main`'s history. Evidence comes from `scripts\invoke-pytest.ps1` runs, not a raw test command |
| `/implement-spec`: subagents explore, implement and merge, each implementer in its own worktree | A fresh worktree needs `uv sync` first. If the exploration step runs on the built-in Explore agent, put any repo rule it must follow in its prompt. The integration branch reaches `main` by squash merge like any other branch |

## Whole-spec implementation: which skill Sean invokes is the decision

Two skills implement a whole spec across worktrees, and the choice between them is not a judgment
call for the agent. `/implement-spec` means the work is done by Claude's own subagents;
`/herdr-dispatch` means it is handed to another model (agy, Codex). Whichever one Sean invokes
settles who executes — do not ask, and do not substitute one for the other.

Rules the skills get right and this repo keeps unchanged: `prototype`'s throwaway branch out of `main`
with a pointer from the issue, and `domain-modeling`'s three-condition gate for opening an ADR.

## Why a routing table and not a fork

A fork carries the whole rule set but has to be re-diffed against every upstream release. A routing
table costs nothing on upgrade, but only covers what someone remembered to write down.

That trade-off has already bitten this repo once: `docs/agents/domain.md` used to say only *"don't
mention `CONTEXT.md`, don't suggest creating one"*. Agents obediently did not create it — and also
never read the real glossary, because nothing pointed them there. No error, no signal.

So: **state the positive target, never just the prohibition**, and treat a routing line as unverified
until an agent that read it lands on the right file. Cheap check — give a fresh Explore agent this
file and nothing else, then ask where the glossary lives, how tests are run, and whether a prototype
may open the default database.

Lines whose failure would cause real damage do not stay prose-only. The test-entry rule is enforced
by a contract test; the production-DB rule is currently prose, and should grow a check the first time
anything actually reaches for the default path.
