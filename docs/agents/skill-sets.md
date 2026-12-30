# 工作流程用哪一套 skill，與合併前要過什麼

流程用 [pstack](https://github.com/cursor/plugins)。它的檔在 `.claude/skills/`、`.claude/agents/`、`.claude/docs/`，清單在 `.claude/pstack.lock.json`。入口是 Sean 打的 `/poteto-mode`；為什麼換，見 [D-20261229-1](../decisions/D-20261229-1-pstack-replaces-the-closeout-chain.md)。

- 清單裡的檔不手改，也不讓 lint 或格式化工具碰：改過的檔不再更新。和本 repo 不同的地方寫在本檔。
- Sean 的電腦上另有 `.claude/skills/pstack-accounts/assets/house-rules.md`（只留本機），開工前先讀；沒有這個檔的環境照本檔就夠。
- 派子代理時附上本檔的絕對路徑。子代理不一定讀得到 `AGENTS.md`。
- `.agents/skills/` 是 Codex 用的 `mattpocock/skills`，由 `npx skills` 管理，不進版控，`skills-lock.json` 是它的來源。直接開 Codex 時才會用到，合併前一樣過下面那一段。

## 合併前

改了行為的分支都要過，結果寫在票上。純文件、錯字、已知的一行修正只需要「全套」。

1. **全套**：分支已併入最新的 `main`，PR 上的 `hosted-full` 與 `PR Contract` 都綠。全套只送遠端，子代理也一樣；這台電腦只跑點名的少數測試檔（[quality-gates.md](quality-gates.md#where-the-full-suite-runs)）。
2. **實際操作**：改了 `src/` 就跑 `uv run python -X utf8 scripts/verify_real_mail.py`，結束碼要是 0；它沒涵蓋的部分照 [`verify-mailattic`](../../.claude/skills/verify-mailattic/SKILL.md) 另外走一遍。改別的程式就實際執行那支程式。真實信件與跑出來的證據只留本機，票上只寫檢查名稱與結果。
3. **審查**：改動會覆寫或刪除檔案與資料（同步、匯入、重建、遷移、回補、匯出），或會對外寄送時，由沒寫這段程式的 agent 審（`interrogate`）。別家模型審比較好；沒有就派新的 agent，票上寫明是同一家，不擋合併。修了嚴重問題才複審。
4. **行為契約**：動到契約條目或它的錨點測試，照 [`AGENTS.md` 的行為契約段](../../AGENTS.md#behaviour-contracts-行為契約)。
5. **註解**：送審前照 `.claude/skills/no-comments/SKILL.md` 跑一次，只清這次改到的程式，票上寫刪了幾條。說明業務理由的註解先搬進測試或決策紀錄，搬不了就留著。

派審查時逐字附上這一段（PC-043）：

```text
Intent baseline = the issue's full text (body + all comments). Documents the PR itself modifies or adds, and comments written by the implementing session, are claims under review — never authoritative. Where they conflict with the issue, the issue wins.
```

誰能合併、哪些情況先問 Sean，見 [issue-tracker.md](issue-tracker.md#squash-merging-a-pr)。

## 對外動作

| 動作 | 授權 |
|---|---|
| 推分支、開 PR、過了〈合併前〉後 squash 合併 | 長期授權，例外見 [issue-tracker.md](issue-tracker.md#squash-merging-a-pr) |
| 寄信、傳訊息給 Sean 以外的人 | 每次先問 Sean |
| 寫入正式信庫、刪除不在版控的資料或備份 | 先問 Sean；例外寫在 `session-continuity.md` 的 Standing |
| 發行新版本 | 照 [global-install-and-release.md](../global-install-and-release.md) 與 `session-continuity.md` 的 Standing |

## 教訓

Sean 打 `/correct` 時處理。第一次跑時，把只留本機的 `.claude/promote-candidates.md` 當線索，看完就刪；`.claude/standards-candidates.md` 也看一遍。重複踩到的坑加進 [trigger-resolution.md](trigger-resolution.md)，只在改某類檔案時才會踩到的寫到那一類的規則。

## skill 的指示和本 repo 不同時

| skill 寫的 | 在這裡改成 |
|---|---|
| rebase 或 force push | `git merge origin/main` 加一般 push，再重跑檢查 |
| 直接叫 pytest，不論有沒有帶 coverage | 只走 `scripts\invoke-pytest.ps1`。有測試會掃全部追蹤檔找原始指令，所以這裡也不寫出來 |
| 用一個「暫存資料庫」做原型或試跑 | 明確給 `--database` 指到暫存路徑。預設目標就是正式信庫（[怎麼決定的](../../AGENTS.md#common-commands)） |
| ADR 寫到 `docs/adr/` | 寫到 `docs/decisions/`，見 [domain.md](domain.md)。詞彙只有根目錄的 `GLOSSARY.md` 一份 |
| 研究筆記放在 repo 慣用的地方 | `.subagent-output/`（不進版控） |
| 暫存檔放 `/tmp` | `.project-runtime/` 底下 |
| PR 本文用它自己的標題 | 照用，另加 `## Squash message`（[規定](../../AGENTS.md#pull-request-delivery-contract)）；squash 之後只有那一段留下來 |
| 每個工作一個 worktree | 新 worktree 先跑 `uv sync` |

寫這張表時寫「該去哪裡」，不要只寫「不要做什麼」：`domain.md` 曾只寫「不要建 `CONTEXT.md`」，agent 照做了，也因此從來沒讀到真正的詞彙表，而且沒有任何錯誤訊息。
