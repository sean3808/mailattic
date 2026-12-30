---
id: D-20261230-1
date: 2026-12-30
status: accepted
title: mailattic skill 包進安裝檔，bes skill-path 印出位置，發行不再複製到別處
supersedes:
  - D-20261106-2
---

## Context

[D-20261106-2](D-20261106-2-skill-ssot-deploy-only-on-release.md) 讓 `release.ps1` 在發行時把 `skills/mailattic/` 複製到維護者的另一個 repo。理由是 skill 必須和已發行的 `bes` 配對：agent 讀到比安裝版新的 skill，會照說明呼叫一個不存在的介面。這個理由仍然成立。

複製的做法有三個問題：

- 安裝 `bes` 的人拿不到 skill。
- 發行後還要到另一個 repo 提交複製過去的檔案（#256）。
- 部署腳本把維護者的本機路徑寫死成預設值。

## Decision

- `skills/mailattic/` 仍是唯一來源，建置時由 hatch 的 `force-include` 包成 `mailattic/skills/mailattic/`。skill 和 `bes` 在同一個安裝檔裡，一定配對。
- `bes skill-path` 印出安裝後的資料夾；editable 安裝沒有包進去的副本，印 repo 的 `skills/mailattic/`。
- 使用者自己把 agent 的 skill 資料夾連結到它，安裝程式不建立連結。重裝後路徑不變。
- `release.ps1` 在寫 evidence、建 tag、push 之前，核對安裝好的資料夾和發行 commit 追蹤的檔案逐檔相同、沒有多出的檔。
- 複製腳本、`MAILATTIC_SKILL_SSOT` 與提醒提交的步驟全部移除。

## Rejected alternatives

- **保留複製，把路徑改成必填的設定**：安裝的人還是拿不到 skill，另一個 repo 的提交也還在。
- **安裝時自動建立連結**：會動使用者 agent 的設定資料夾，而且每種 agent 放的位置不同。

## Consequences

- 取代 D-20261106-2，也取代 [D-20260602-2](D-20260602-2-skill-dev-canonical-in-repo.md) 裡「SSOT repo 是下游 release copy」的部分；dev-canonical 在本 repo、CLI 與 skill 同一個改動一起改，仍有效。
- 以前複製出去的副本不會再更新。還連到那份副本的 agent，要改連到 `bes skill-path` 印出的資料夾。
- `.env*` 與 `*.pyc` 靠 `uv build` 先建 sdist 時排除，排除規則明寫在 `pyproject.toml`：checkout 路徑本身符合某條 `.gitignore` 規則時，hatchling 會整份忽略 `.gitignore`。`force-include` 本身不套任何排除：直接從工作目錄建 wheel（`uv build --wheel`、`uv tool install .`）仍會把它們帶進去，所以安裝與發行一律走安裝腳本或 `uv build`。
