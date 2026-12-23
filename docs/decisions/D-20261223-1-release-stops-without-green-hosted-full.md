---
id: D-20261223-1
date: 2026-12-23
status: accepted
title: 沒有綠的 hosted-full 就停止發行，全套測試不在本機跑
---

## Context

[D-20261118-1](D-20261118-1-release-accepts-head-hosted-full.md) 讓 `scripts/release.ps1` 在 `HEAD` 的 `hosted-full` 還在跑、排隊中或查不到時，退回本機跑 `-Route Full`。Sean 於 2026-12-23 規定全套測試沒有特別原因不在自己的電腦跑，兩者衝突。

Sean 在 issue #203 的定案（原文）：

- 「**發行**：`HEAD` 沒有綠的 `hosted-full` 就停下來，等 CI 綠了再發行。不退回本機跑全套，也不把 Test Runner 的綠燈當成發行證據。」
- 「**全套送哪裡**：公開專案先送 CI，CI 滿了才用 Test Runner；私有專案送 Test Runner。本 repo 是公開的，照前者。」

## Decision

1. `scripts/release.ps1` 第 2 階段只有 `HEAD` 的 `hosted-full` 成功才繼續。排隊中、還在跑、查不到、查詢失敗、失敗或被取消都停下：不重裝、不寫 release evidence、不打 tag、不 push，任何路徑都不呼叫 `-Route Full`。
2. Test Runner 的綠燈不是發行證據。
3. 全套測試先送 CI；CI 滿了才先 commit 再用 `test-executor` 送 Test Runner。散測可在本機跑。做法見 [quality-gates](../agents/quality-gates.md#where-the-full-suite-runs)。

取代 D-20261118-1 的 Q3 前半（「還沒跑完就直接退回跑本機 Full、不等」）與 Q1 的「查不到才退回跑本機 Full」；該決定的其餘部分（認 `HEAD` 的 `hosted-full`、固定跑兩個本機限定的 Targeted 測試檔、失敗一律停下、不改 evidence schema）保留。[D-20261113-1](D-20261113-1-hosted-windows-full-is-merge-evidence.md) 的「本機 Full 仍是開發檢查及備援」也不再成立。

## Rejected alternatives

- **Test Runner 綠燈也算發行證據**：CI 塞住時仍能發行，但發行腳本要多認一種證據。
- **在 `release.ps1` 輪詢等待 CI**：停下再重跑就夠，等待迴圈會多出逾時與中斷要處理。
- **加跳過檢查的參數**：這道檢查是為了不發行沒測過的程式，留後門等於沒有檢查。

## Consequences

- CI 還沒綠、GitHub 查不到或 Actions 故障時無法發行，要等 CI 恢復。
- launcher 的 `-Route Full` 保留，給 CI 與 Test Runner 用。
