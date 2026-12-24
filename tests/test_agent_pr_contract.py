"""Guards for the agent-facing harness contracts: PR delivery and the brief."""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS = REPO_ROOT / "AGENTS.md"
TRIAGE_LABELS = REPO_ROOT / "docs" / "agents" / "triage-labels.md"

MARKDOWN_HEADING = re.compile(
    r"^(?P<marks>#{1,6})\s+(?P<title>.+?)\s*#*\s*$", re.MULTILINE
)

# What every session pays for. Codex stops reading project instructions at 32 KiB and
# Claude follows a shorter file better, so growth has to be a decision, not drift.
ALWAYS_LOADED_BUDGET = 19_000
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)


def _heading_section_ranges(markdown: str) -> dict[str, tuple[int, int]]:
    """Map GitHub-style heading anchors to their Markdown section ranges."""
    headings = list(MARKDOWN_HEADING.finditer(markdown))
    sections = {}
    seen: dict[str, int] = {}
    for index, match in enumerate(headings):
        title = match.group("title").lower()
        anchor = re.sub(r"[^\w\- ]", "", title)
        fragment = re.sub(r" +", "-", anchor)
        # GitHub suffixes repeated headings -1, -2, ...; without it the later
        # twin silently overwrites the first and `#dup-1` looks dead.
        seen[fragment] = seen.get(fragment, -1) + 1
        if seen[fragment]:
            fragment = f"{fragment}-{seen[fragment]}"
        level = len(match.group("marks"))
        end = next(
            (
                later.start()
                for later in headings[index + 1 :]
                if len(later.group("marks")) <= level
            ),
            len(markdown),
        )
        sections[fragment] = (match.start(), end)
    return sections


def _section(path: Path, fragment_prefix: str) -> str:
    """Return the Markdown of the one section whose anchor starts with the prefix."""
    markdown = path.read_text(encoding="utf-8")
    spans = [
        span
        for fragment, span in _heading_section_ranges(markdown).items()
        if fragment.startswith(fragment_prefix)
    ]
    assert len(spans) == 1, f"{path.name}: {fragment_prefix!r} matched {len(spans)}"
    start, end = spans[0]
    return markdown[start:end]


def test_ready_for_agent_brief_is_declared_to_be_the_review_baseline():
    """The brief reaches the reviewer, so 不做 entries need a diff-only bar.

    Honest boundary: this asserts the rule is stated, not that any real brief
    obeys it. That is the ceiling for a documentation rule — #122 already
    rejected the stronger version (scanning issue comments needs the API and
    stays red forever against history).
    """
    section = _section(TRIAGE_LABELS, "applying-ready-for-agent")
    assert "second reader" in section
    assert "intent baseline" in section
    assert "reading only the diff" in section


def _always_loaded() -> list[Path]:
    """AGENTS.md plus everything it pulls in through `@path` imports."""
    files, queue = [], [AGENTS]
    while queue:
        path = queue.pop()
        if path in files:
            continue
        files.append(path)
        # Claude Code expands `@path` anywhere in a line, but not inside code.
        prose = CODE.sub("", path.read_text(encoding="utf-8"))
        targets = (path.parent / m for m in re.findall(r"(?<!\S)@([\w./-]*\w)", prose))
        queue += [t for t in targets if t.is_file()]
    return files


def test_always_loaded_documents_stay_within_budget():
    files = _always_loaded()
    assert len(files) > 1, "the `@docs/agents/trigger-resolution.md` import is gone"
    # Count LF bytes: a CRLF checkout must not decide the verdict.
    size = sum(len(f.read_bytes().replace(b"\r\n", b"\n")) for f in files)
    names = " + ".join(f.relative_to(REPO_ROOT).as_posix() for f in files)
    assert size <= ALWAYS_LOADED_BUDGET, (
        f"{names} = {size} bytes, budget {ALWAYS_LOADED_BUDGET}. "
        "Every session loads these: slim AGENTS.md and the related docs with "
        "`/skill-optimization`. Do not drop clauses to fit or raise the budget."
    )


def test_budget_failure_says_to_slim_with_skill_optimization(monkeypatch):
    """The agent that overruns reads only this message, so the way out is in it."""
    monkeypatch.setitem(globals(), "ALWAYS_LOADED_BUDGET", 0)
    with pytest.raises(AssertionError, match="/skill-optimization"):
        test_always_loaded_documents_stay_within_budget()


def test_agents_md_indexes_every_contract_title():
    """根檔的索引是契約表標題的第二份拷貝；少一條，agent 就不知道要先讀那一列。"""
    table = (REPO_ROOT / "docs" / "behaviour-contracts.md").read_text(encoding="utf-8")
    row = re.compile(r"^\| (\d+) \| \*\*(.+?)\*\*( \((?:CLI|MCP) form)?", re.MULTILINE)
    # A title may cite its ADR inside the parentheses; the index leaves that out.
    titles = {
        number: re.sub(r", \[D-[^)]+\)", "", title) + (f"{form})" if form else "")
        for number, title, form in row.findall(table)
    }
    index = dict(
        re.findall(
            r"^- #(\d+) (.+)$",
            _section(AGENTS, "behaviour-contracts"),
            re.MULTILINE,
        )
    )
    assert titles
    assert index == titles, "AGENTS.md index does not match docs/behaviour-contracts.md"


def test_contract_section_links_to_the_table():
    """/closeout 的契約閘只從這一段的連結找到契約表；連結移走，閘就靜默瞎掉。"""
    section = _section(AGENTS, "behaviour-contracts")
    assert "](docs/behaviour-contracts.md)" in section, (
        "keep the link to docs/behaviour-contracts.md inside this section: "
        "/closeout's contract gate finds the table only through it"
    )


def test_pr_delivery_section_states_every_requirement():
    """PR 範本與三份文件都指到這一段；CI 只擋得到標題與 Closes。"""
    section = _section(AGENTS, "pull-request-delivery-contract")
    for phrase in ("`## Squash message`", "why", "`Closes #n`", "**ready for review**"):
        assert phrase in section, f"PR delivery section no longer states {phrase}"


@pytest.mark.parametrize("folder", [".", "src"])
def test_claude_md_only_imports_agents_md(folder):
    """Claude Code 只經這一行載入 AGENTS.md；它壞掉時 Claude 會靜默失去整份正典。"""
    claude = (REPO_ROOT / folder / "CLAUDE.md").read_text(encoding="utf-8")
    # 只容許結尾空白：行首縮排四格會讓 Markdown 把它當成程式碼區塊、import 失效。
    assert claude.rstrip() == "@AGENTS.md"
