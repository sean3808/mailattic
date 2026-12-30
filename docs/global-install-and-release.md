# 全域安裝、DB 路徑解析、每日排程與 CLI 發行

## 一次性設定（跨專案使用）

讓其他專案的 Claude Code / Codex subagent 直接 `bes search ...` 而不必 cd 過來：

```powershell
# 1. 全域 build-snapshot install（清 dist → uv build wheel → uv tool install --force <wheel>，非 editable）
pwsh -ExecutionPolicy Bypass -File C:\IT_Projects\mailattic\scripts\install-global.ps1

# 2. 在 config 指定中央 DB：沒有 config 才從範本複製，已有的不覆寫
#    設了 MAILATTIC_CONFIG 時 bes 讀它指的檔，否則讀 APPDATA 底下那個
$config = if ([string]::IsNullOrWhiteSpace($env:MAILATTIC_CONFIG)) { Join-Path $env:APPDATA 'mailattic\config.toml' } else { $env:MAILATTIC_CONFIG }
if (-not (Test-Path $config)) {
    New-Item -ItemType Directory -Force (Split-Path $config) | Out-Null
    Copy-Item C:\IT_Projects\mailattic\config.example.toml $config
}
notepad $config   # 把 database 填成中央 DB 的絕對路徑；範本的其他佔位路徑一併改成實際值
```

3. 存檔之後再驗證：任意 cwd 開新 shell 跑。先照[下方](#mailattic_db-的檢查與清除)確認 `MAILATTIC_DB` 沒有設，否則驗到的不是 config 指的 DB。

```powershell
bes search --keyword test --limit 1
```

移除：`uv tool uninstall mailattic`。config 檔與 repo 內的 `uv run bes` 共用，不再使用本專案才刪；以前設過 `MAILATTIC_DB` 的話照[下方](#mailattic_db-的檢查與清除)清掉。

**全域 = build 快照、開發 = working tree**：全域 `bes` 是 non-editable wheel 快照，不跟 repo working tree 走。開發本專案自身仍用 `uv run bes`。取捨理由見 [D-20260527-1](decisions/D-20260527-1-global-bes-is-build-snapshot.md)。

## 版本編號

`bes --version` 印的字在建置時寫進安裝檔。`install-global.ps1` 與 `reinstall-global.ps1` 用 `scripts/build-label.ps1` 算出編號，經環境變數 `MAILATTIC_BUILD_LABEL` 交給 `hatch_build.py`；`release.ps1` 把 `-Tag` 傳給 `reinstall-global.ps1`，因為安裝當下 tag 還沒建。各種輸出的意思見 [cli-reference.md](cli-reference.md#bes---version)。

## 路徑解析

**DB 路徑 fallback 順序**：`--database <path>` flag > `MAILATTIC_DB` env var > config 的 `database`；空字串或 whitespace-only env var 視為 unset。新機器先參考 [`config.example.toml`](../config.example.toml) 建立 `%APPDATA%\mailattic\config.toml`，或以 `MAILATTIC_CONFIG` 指定檔案；config 只放路徑，不放帳密。

### `MAILATTIC_DB` 的檢查與清除

`MAILATTIC_DB` 會蓋過 config：它設著的時候，改 config 的 `database` 不會換掉目標，`bes`、維護腳本與每日排程都一樣。一般安裝不需要設它。

```powershell
# 檢查三個範圍：目前 process、使用者、系統；等號後面空白代表沒設
foreach ($scope in 'Process', 'User', 'Machine') {
    "$scope = $([Environment]::GetEnvironmentVariable('MAILATTIC_DB', $scope))"
}

# 清除：只清有設值的範圍
foreach ($scope in 'Process', 'User', 'Machine') {
    if ([Environment]::GetEnvironmentVariable('MAILATTIC_DB', $scope)) {
        [Environment]::SetEnvironmentVariable('MAILATTIC_DB', $null, $scope)   # Machine 有設值時要用系統管理員身分
    }
}
```

清掉之後，已經開著的 shell 與程式（含 Claude Desktop）仍帶著舊值，要重開。

**`bes sync-imap` 的 default 由 config 提供**：`imap_env_file` / `maildir_root` / `log_dir` 請填絕對路徑，從任意 cwd 呼叫（含跨專案 subagent 與 Windows Task Scheduler）行為一致。要切位置請走顯式 flag（`--env-file` / `--maildir-root` / `--log-dir` / `--database`）或既有 env var。

## 每日 IMAP sync 排程（Windows Task Scheduler）

排程直接呼叫**全域 `bes.exe sync-imap`**（native，不走 Docker / WSL；source-of-truth 是 `scripts/mbsync-daily.xml`，安裝時代換 placeholder 並轉 UTF-16 LE BOM 後 `schtasks /create /xml`）。`BesPath` 未指定時由 `uv tool dir --bin` 解析，路徑不存在直接 fail loud —— 先跑 `install-global.ps1`。

```powershell
pwsh -ExecutionPolicy Bypass -File scripts/install-task-scheduler.ps1
# 預設每日 08:45 (local)；-StartTime "09:00" 可調；-Uninstall 移除

Get-ScheduledTaskInfo -TaskPath '\MyTasks\' -TaskName 'mailattic mbsync daily'   # LastRunTime / LastTaskResult
Start-ScheduledTask   -TaskPath '\MyTasks\' -TaskName 'mailattic mbsync daily'   # 手動觸發測試
# 觸發後檢查 .mailattic-work/logs/mbsync-<今日>.log 應出現新一行五欄位
```

**排程寫哪個信庫**：安裝時不帶 `-DbPath`（預設），工作只執行 `bes.exe sync-imap`，每次執行才依[路徑解析](#路徑解析)的順序取得 DB，改 config 的 `database` 下次執行就生效；`MAILATTIC_DB` 有設時以它為準，改 config 不會換掉目標。帶 `-DbPath <path>` 則把該路徑以 `--database` 寫進工作，優先於 env var 與 config。**已安裝、寫死了路徑的工作不會自己改**：要套用新預設，以系統管理員身分重跑一次安裝器。

排程不得 spawn container 或 WSL shell（[D-20260602-1](decisions/D-20260602-1-native-windows-daily-sync.md)）；repo 內原本保留的 Docker / mbsync 同步路徑已刪除（[D-20261224-1](decisions/D-20261224-1-retire-docker-mbsync-sync-path.md)）。工作名稱與 log 檔名裡的 `mbsync` 是沿用的舊名，指的就是現行的 native 同步。

## 發行流程

**⚠️ 因果方向（最常記反的一條）：打 tag 不會觸發任何 rebuild。** 反過來 —— 先由 `release.ps1` 建好並寫下 release evidence，pre-push guard 才放行那個 tag。手動 `git tag` + `git push` 一定被擋：

```
[bes-release-guard] BLOCKED bes-vX: release tags must be annotated and created by the release workflow
[bes-release-guard] Recovery: pwsh -ExecutionPolicy Bypass -File scripts/release.ps1 -Tag bes-vX
```

guard（`scripts/guard-release-tag.py`，掛 pre-push）是**唯讀 fail-closed 擋門，只擋不建**；它的存在就是防止手打 tag 假裝發行過。

**要哪一個？** 只想本機／本 repo 用到新行為 → 什麼都不用做（`uv run bes` 吃 working tree）。想讓**其他專案的 subagent** 吃到新行為 → 必須發行，因為全域 `bes` 是 build 快照。

| 情境 | 指令 |
|---|---|
| 正式發行（從乾淨 `main`） | `pwsh -ExecutionPolicy Bypass -File scripts\release.ps1 -Tag bes-vYYYY.MM.DD.N` |
| 未定案的本機更新（只重建全域 bes，不寫 evidence / 不建 tag / 不 push） | `pwsh -ExecutionPolicy Bypass -File scripts\reinstall-global.ps1` |
| 新 checkout 裝 guard（一次） | `pwsh -ExecutionPolicy Bypass -File scripts\install-release-pre-push.ps1` |

- tag 格式固定：日期 + 當日序號。`release.ps1` 一支包辦：測試驗證（查詢 `HEAD` 在 `ci.yml` 的 `hosted-full` job：成功才繼續，並印出採用的 run URL；還在跑或排隊中就停下，等 CI 綠了再重跑發行；查不到就停下，先 `gh workflow run ci.yml --ref main`，綠了再發行；查詢本身失敗、job 失敗或被取消也直接報錯停下；任何情況都不在本機跑全套。通過後固定以 `-Route Targeted` 跑 `tests/test_recipient_rebuild_audit.py` 與 `tests/test_recipient_rebuild_apply.py`）→ non-editable reinstall → `bes --help`、`bes --version` 等於 `-Tag` + package manifest 驗證 → skill SSOT 同步與逐檔核對 → Git-local evidence → annotated tag → atomic push → GitHub Release。
- **GitHub Release 與 PR 分類標籤**：`atomic push` 成功後，本機接著執行 `gh release create <tag> --verify-tag --generate-notes` 建立 GitHub Release，發行說明由 `.github/release.yml` 依 PR 標籤自動分組；若這一步失敗只回報重試指令並以非零結束碼停止，不撤回已推送的 tag。開 PR 時請貼上對應的分類標籤（`breaking-change`、`enhancement`、`bug`、`documentation`、`dependencies`；不需列入發行說明的改動貼 `skip-changelog`）。
- **發行完成包含 skill**：同一個乾淨 main commit 的 BES、`skills/mailattic/` 操作說明與附帶工具一起交付。release 呼叫 `deploy-skill-to-ssot.py --verify-required`，只部署 Git tracked 檔案，再核對內容；目標沿用 `MAILATTIC_SKILL_SSOT` 或部署腳本內建 SSOT 路徑。ignored/untracked 產物不複製，SSOT 清單外檔案不動，也不 commit/push SSOT repo。
- **發行成功後，要到下游 repo（`MAILATTIC_SKILL_SSOT` 所在的 repo）提交這次部署的檔案**（#256）：推送成功後，腳本會列出還沒 commit 的部署檔案，沒有列就不用做；若印出 `Could not check`，或推送失敗後改用手動重推（這時不會列出），自己跑 `uv run --locked --exact python scripts/deploy-skill-to-ssot.py --report-uncommitted` 查。只用具名路徑 `git add` 列出的檔案，以 `git diff --cached --name-only` 核對暫存清單只有這些，再 commit；確認 commit 成功後，另下一次指令 push。commit 訊息：`chore(mailattic): 同步 <tag> 發行的 skill 內容`。那個 repo 有其他寫入者，不收會被掃進別人的 commit，或被當成來路不明的改動還原。
- **SSOT 階段失敗即停止**：複製失敗、來源檢查而跳過、同步後內容仍不同，都不得新增成功 evidence/tag/push。此時 BES 已安裝，不會自動回復；修正錯誤後以原 `-Tag` 和 `-Remote` 重跑 release。已一致的 skill 可安全重驗。
- **普通 `git push` 只是遠端備份，不代表 CLI 發行。** 因為要求乾淨 main，**文件／程式碼改動要先 commit 完再發行**，tag 才會指向含該改動的 commit。
- **「乾淨」包含未追蹤檔**（`git status --porcelain --untracked-files=all` 必須為空；被 git 忽略的檔不算）。開發目錄有別的 session 留下的改動時，可改從日常 checkout（同一個 `origin`、已 `git pull --ff-only` 到同一個 main）發行。發行最後一步是 `git push --atomic <remote> main <tag>`：跑的期間不要從別處推 main，否則 atomic push 被拒，要照錯誤訊息的指令重推。
- **本機測試數可能比乾淨 checkout 多**：開發目錄有被 git 忽略的 `tests/test_recipient_rebuild_*.py`（本機用、不進版控），launcher 一樣會收進去。比對兩邊的 passed 數字前先扣掉這幾支。
- pre-commit framework 會接管 `.git/hooks/pre-push`，guard 以 `pre-push.legacy` 形式被串接執行。
- **skill 只隨 release 部署**：main commit 不再觸發 skill 同步（[D-20261106-2](decisions/D-20261106-2-skill-ssot-deploy-only-on-release.md) 取代 D-20260820-4），SSOT 上的 skill 因此一定跟同一次發行的 `bes` 配對。正式 release 自己確認 SSOT 一致；不走 GitHub Actions / self-hosted runner，也不依 tag 修改 `pyproject.toml` package version。

## 暫存 maildir 與憑證檔

- **`.mailattic-work/maildir/` 是 7 天暫存跳板**：sync 後 prune mtime > 7 天且已 durable 進 DB 的 `.eml`（失敗的保留）；DR 靠 PST + DB 備份。手動 backfill 用隔離的 work maildir（顯式 `--maildir-root`）（[D-20260703-1](decisions/D-20260703-1-maildir-is-7day-scratch.md)）。
- **憑證檔**：outbound 三命令（`draft-reply` / `send-draft` / `send-batch`）的寄件設定檔比照 DB 路徑解析：`--env-file` > `MAILATTIC_SMTP_ENV_FILE` > config 的 `smtp_env_file`；寄件帳號靠呈審時的 `From:` 被看見（[D-20260915-1](decisions/D-20260915-1-smtp-settings-file-resolved-by-bes-with-from-shown-at-review.md)）。`MAIL_SERVER_ENV_PATH` 只在 WSL 內手動跑 `bes scrape-archive` 時需要（排程已停用）。
