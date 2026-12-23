---
id: D-20261224-1
date: 2026-12-24
status: accepted
title: Docker / mbsync 同步路徑退役，IMAP 同步只剩 bes sync-imap（暫定，待 Sean 確認）
---

> **暫定**：這是 PM 判定（issue #237，選項 A），Sean 還沒確認。Sean 確認後刪掉這段與標題的「（暫定，待 Sean 確認）」；要保留這條路徑，就還原帶進本決定的那一個 PR，再補上 Context 列的三個缺口。

## Context

[D-20260602-1](D-20260602-1-native-windows-daily-sync.md) 把每日同步改成 `bes sync-imap` 時留了一句：「Docker / mbsync 路徑保留，但只供 PST backfill / 歷史匯入這類手動、重型、一次性的作業。」

這個用途不存在：container 的入口 `docker/run_sync.py` 只做 IMAP，從來不匯入 PST；重建的 PST 匯入已改走 Outlook（[D-20260903-1](D-20260903-1-recipient-rebuild-extraction-on-windows-outlook.md)）。正式程式沒有別處呼叫它背後的 `run_sync_job`。

它是第二份同步實作，而且沒跟上主路徑：

- 有信件解析失敗時仍以 exit 0 結束，不符合 [D-20260709-1](D-20260709-1-sync-fails-loud-on-ingest-failure.md) 的大聲失敗。
- 不拿同步鎖，可以和每日同步同時寫同一個信庫。
- 寫同一種同步 log，失敗的那次會被讀成「最近一次成功同步」。

## Decision

刪除這條路徑：`docker/`、`scripts/bootstrap-wsl-docker.sh`、`imap_runtime.py` 裡只有它用的函式，以及只測它們的測試。IMAP 同步只剩 `bes sync-imap`（native `imaplib`）這一份實作。

取代 D-20260602-1 的「Docker / mbsync 路徑保留，但只供 PST backfill / 歷史匯入這類手動、重型、一次性的作業。」一句；該決定的其餘部分（Windows Task Scheduler 直接觸發 `bes sync-imap`、排程不得 spawn container 或 WSL shell）不變。

不在本決定內：

- readpst 匯入路徑照留（#4 已裁決）。
- 每日排程工作與 log 檔名裡的 `mbsync` 是沿用的舊名，屬於現行的 native 同步，不改。
- WSL 寫入 `/mnt/<drive>` 的限制（[D-20260525-1](D-20260525-1-no-wsl-write-to-mnt-drive.md)）不變。

## Rejected alternatives

- **保留並補上三個缺口**：要維護第二份同步實作，卻沒有任何作業用得到它。

## Consequences

- 本機 maildir 仍可用 `bes import --maildir` 匯入，包括 mbsync 產生的目錄。
- 只刪 repo 裡的檔案。WSL 內的 Docker、既有 image 與 WSL 鏡像都不動；鏡像還是舊程式時，舊 image 仍跑得起來，也仍有上述三個缺口，不要再用。鏡像同步到新版後，它會因為找不到 `run_logged_sync_job` 而在啟動時失敗。
