---
id: D-20261229-1
date: 2026-12-29
status: accepted
title: 工作流程改用 pstack，/closeout 退場，審查看範圍不看大小
---

## Context

原本的流程是 mattpocock skillset 的 `/implement`、`/code-review`，再接全域的 `/closeout`。Sean 決定所有專案換成 pstack，兩套並存會讓「合併前要過什麼」有兩個答案。

[D-20260820-1](D-20260820-1-review-trigger-is-change-size-not-pr.md) 用變更大小決定要不要語意審查，M 與 L 一律審。大小和出錯的代價無關：改一行同步邏輯可能覆寫信件，改三百行說明文件不會。

## Decision

- 流程用 pstack，入口是 Sean 打的 `/poteto-mode`。它的檔照官方版本進版控，不修改；和本 repo 不同的地方寫在 `docs/agents/skill-sets.md`。
- `/closeout` 退場。合併前要過的四項（全套、實際操作、審查、行為契約）寫在 `docs/agents/skill-sets.md` 的〈合併前〉。誰能合併、哪些情況先問 Sean，都不變。
- 審查看範圍：會覆寫或刪除檔案與資料、會對外寄送的改動才審。取代 D-20260820-1 的「觸發語意 review 的是變更 size」。
- 行為契約條目與錨點測試不變。「列出每處改動與授權原句」改由做這張票的 agent 寫在票上，沒有授權就等 Sean。

## Rejected alternatives

- **留著 `/closeout` 當 pstack 的最後一步**：它的審查與測試兩格和〈合併前〉重複，而且規則住在 repo 外，雲端讀不到。
- **沿用大小門檻**：多審的是不會造成損失的改動，漏掉的是小而危險的。

## Consequences

- 契約把關少了機械檢查。剩下的防線是 `AGENTS.md` 的規則、`.claude/hooks/contract_gate_reminder.py` 的提醒與錨點測試本身。
- `pyproject.toml` 的 `[tool.closeout]` 留著，因為 Test Runner 的送測工具與全域的測試守門 hook 還在讀。
- 帳號設定（哪些模型由哪個帳號付）只留在本機，不進這個公開 repo。
