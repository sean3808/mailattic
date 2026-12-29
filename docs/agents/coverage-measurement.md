# Coverage and test-duration measurement

How to produce and read diff coverage, and what the scheduled CI measurement job reports. The gates themselves are in [quality-gates.md](quality-gates.md).

## Diff coverage evidence

Answers one question before a merge: **which executable lines and branches that
this change added or modified were never exercised by a test?** It is not a
global percentage chase and it does not replace a spec's acceptance tests.

```powershell
pwsh -NoProfile -File scripts\report-diff-coverage.ps1 `
  -RepositoryRoot . `
  -ChangeName <change-name> `
  -R <full sha of local origin/main> `
  -B <full sha immediately before the change> `
  -T <full sha of the committed change> `
  -DeclaredCommitSetManifestPath <path>   # or -DeclaredCommitSet <one sha>
```

Spell that last argument in full — `-DeclaredCommit...` is an ambiguous prefix
of the two parameter names, and PowerShell rejects it rather than guessing.

**A change of more than one commit must use the manifest form.** Under
`pwsh -File`, `-DeclaredCommitSet` reliably carries a single SHA and no more:
several bare SHAs cannot bind to one array parameter, and a comma-joined string
arrives as one argument. That is not much of a loss — a manifest is the better
provenance story regardless, since it is reviewed on its own and the run records
its hash next to the set it supplied.

Report-only: **no `fail_under`, no `--fail-under`, and no percentage of any
kind changes the exit status.** A test failure, a tool failure, a missing or
malformed XML, a path mismatch, an unresolved commit, or snapshot drift is
still a non-success — those mean the measurement is invalid, which is a
different thing from the measurement being unflattering.

### Two numbers that are not the same number

The run produces two reports and they answer different questions.

`R...T` is **cumulative stack evidence** whenever local `main` sits above
`origin/main` — it spans every commit in that stack, not just this change.
Its percentage must never be quoted as this change's diff coverage.

`B...T` is the **change-attribution** report, and it is valid only when the
commit set actually reachable in `B...T` exactly equals a *declared* set you
supply separately. That separation is the whole point: if the expected set
were derived from `B...T` too, the comparison would always pass and a stacked
or unrelated commit would ride along unnoticed. The manifest keeps the
declared set, the computed set, and the hash of the declared set's source as
three distinct fields so a reviewer can see what was claimed, what was
measured, and where the claim came from.

Global coverage appears in the terminal output as **health context only**. It
is not a baseline and not a threshold.

### An empty report is not good news

`diff-cover` prints "No lines with coverage information in this diff" both
when the range genuinely changed no production code *and* when the coverage
data failed to line up with the paths Git reports. Those look identical and
mean opposite things — the second one means nothing was measured at all,
while reading as though everything was covered.

The script distinguishes them by independently checking whether the range
touches `src/` before interpreting the result, and an empty production diff is
reported as empty rather than as 100%. If you ever find yourself reading an
empty report by hand, apply the same test before believing it.

### Classifying what comes back

Every uncovered changed line or partial branch gets exactly one of:

- a test was added;
- a reviewed, reasonable exclusion — recorded with its rationale in the
  change's PR, never suppressed in configuration; or
- an explicit follow-up risk with a named owner.

Do not write low-value tests purely to cover defensive or unreachable
branches. Report the results in the change's PR. Coverage is report-only and has
no threshold; the earlier ledger,
[`docs/agents/coverage-evidence.md`](coverage-evidence.md), is retired and kept
as history.

## Test duration and coverage measurement

The `measure-test-metrics` job in `.github/workflows/ci.yml` runs only on the
weekly schedule (`schedule`) and manual dispatch (`workflow_dispatch`). It is
measurement-only and never acts as a PR merge gate. Per-test coverage tracing
slows the suite, so wall-clock tests (for example the conversion-speed checks in
`tests/test_html_table_cells.py`) can fail here while passing in `hosted-full`.
A launcher exit of 1 (tests ran, some failed) therefore becomes a run warning
and the reports are still produced; the failed tests are listed in
`durations.json` `failed_tests`. More than 1% failed or errored tests fails the
analysis step, because the coverage map would be too incomplete to guide test
selection. Any other non-zero launcher exit fails the job.

It invokes `scripts\invoke-pytest.ps1 -Route FullCoverage -CoverageRunId <id>`
(which records `--cov-context=test` in `.coverage` alongside `junit.xml`) and
then runs `scripts/analyze_test_metrics.py` to produce the artifact
`test-measurement-reports`:

- `durations.json`: `top_tests` (`nodeid`, `test_file`, `duration_seconds`,
  `outcome`), `top_test_files` (`test_file`, `duration_seconds`, `test_count`),
  `top_source_modules` (`source_file`, `total_touching_duration_seconds`,
  `proportional_duration_seconds`, `touching_test_count`,
  `touching_test_file_count`), plus the full lists `all_tests` (every test,
  same fields as `top_tests`), `all_test_files` and `all_source_modules`.
- `source-to-tests.json` (`schema_version: 2`): `source_to_test_files` mapping
  each `src/` file (including unmeasured `src/mailattic/*.py` files) to the
  sorted list of `{"test_file": ..., "source": "dynamic" | "import" | "both"}`
  entries formed by unioning per-test coverage contexts (`dynamic`) with
  transitive stdlib `ast` imports from `tests/` and applicable `conftest.py`
  files (`import`), plus `source_file_count`, `covered_source_file_count`,
  `mapped_test_file_count`, `unreferenced_source_files`, and
  `source_files_with_uncontexted_lines`.
  **Known gap**: static AST scanning now covers direct and transitive
  intra-repo imports (including `conftest.py` and `tests/` helpers, excluding
  `if TYPE_CHECKING:` blocks), so tests that depend on a module only at import
  or collection time or via a shared fixture are included. It still does not
  cover dynamic `importlib` imports or subprocess-invoked CLI commands when no
  coverage context or static import links them; when selecting affected tests,
  changes to `source_files_with_uncontexted_lines` module-level code can still
  affect tests that invoke the CLI only via subprocess without importing
  `mailattic`.
- `audit-candidates.json` (`schema_version: 2`): `test_file_candidates` and
  `single_test_candidates` group entries with identical non-empty `src/`
  covered-line bitmasks once per group (`members`, `member_count`,
  `covered_line_count`, `superset_count`, and `superset_test_files` /
  `superset_tests` truncated to `max_superset_groups`), plus
  `test_file_candidate_group_count`, `test_file_candidate_count`,
  `single_test_candidate_group_count`, `single_test_candidate_count`, and
  `zero_src_coverage_test_files` (excluded from subset candidacy).
- `summary.md`: human-readable Markdown summary of all three reports.

`durations.json` also carries `coverage_nodeids_missing_from_junit`: coverage
test contexts whose nodeid the analyzer could not find among the JUnit tests.
More than 1% unjoined fails the job, because per-module durations would
otherwise shrink silently.

Limits to keep in mind when reading the reports:

- **Wider-scope fixtures are attributed to one test.** A session- or
  module-scoped fixture's `src/` lines run under the first test that triggers it
  on that xdist worker, so later tests sharing it look independent of that code,
  and the attribution can shift between runs.
- **A subset candidate is not a deletion candidate.** Coverage compares executed
  lines only, not inputs, assertions or the promise a test guards; tests with
  identical coverage are grouped together. Each removal still needs its own
  ticket.
- **Per-test contexts need the CTracer core.** With coverage 7.15 on Python
  3.13 the default core is CTracer. On Python 3.14+ coverage defaults to the
  `sysmon` core, which drops dynamic contexts (coverage warning
  `no-sysmon-context`); pin `core = "ctrace"` before upgrading the Python
  version this job runs on.

Download the artifact from a completed run with:

```powershell
gh run download <run-id> -n test-measurement-reports -D .project-runtime/ci-metrics
```

Run this measurement locally only when CI is unavailable, to avoid loading the
development workstation with a full instrumented suite run.

In a manual dispatch used only to collect measurements, `hosted-full` also runs
on that branch tree; a red there is not merge evidence (read
`measure-test-metrics`). On a draft-check dispatch it still counts.
