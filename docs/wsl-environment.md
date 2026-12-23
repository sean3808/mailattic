# WSL Environment — mailattic Mail Platform

> 跨 session 冷啟動入口：每次需要在 WSL 操作時直接讀這份，**不要重查**。內容若跟現況不符（distro 升版、repo mirror 位置搬遷等），就地更新此檔，不要另開 session-specific 副本。

## 基本盤

| 項目 | 值 |
|---|---|
| Distro | `Ubuntu-24.04` |
| 觸發指令 | `wsl -d Ubuntu-24.04 -- bash <script>` |
| Python `uv` 二進位 | `/root/.local/bin/uv`（**預設 PATH 不含**，跑前 `export PATH="/root/.local/bin:$PATH"`） |

## Repo 鏡像

| 端 | 路徑 | git 狀態 | 用途 |
|---|---|---|---|
| Windows | `C:\IT_Projects\mailattic` | ✓ git repo | **正典** — 編輯 / commit / push |
| WSL | `/root/projects/mailattic` | ✗ **無 `.git`** | 在 WSL 跑本 repo 程式用的 mirror |

**Sync 規則**（單向 Windows → WSL，安全方向）：
- WSL mirror **不是** git；每次跑 smoke / integration 前必須手動 sync 改動過去
- WSL → Windows 大量小檔禁用（PC-026，見 D-20260525-1）
- WSL 端寫 `/mnt/<drive>` 不看檔案數量，一律改走 robocopy 或 tar bundle（[D-20260525-1](decisions/D-20260525-1-no-wsl-write-to-mnt-drive.md)）：在 Windows 端跑 `robocopy "\\wsl$\Ubuntu-24.04\..." "C:\..." /E /Z /R:2 /W:2 /MT:8`，或先在 WSL 用 `tar -czf` 打包成一個檔再搬。呼叫 wsl 執行腳本時**必須**用 `MSYS_NO_PATHCONV=1` 包裝 wsl 命令 + 寫成 .sh 檔執行（PC-038 + PC-041：Git Bash inline `bash -c '...'` 內含 `/mnt/c/...` 或 `/root/...` 會被 MSYS 翻成 Windows path，$variable 被吞為空字串）

> **🔴 硬性規則 — WSL 端任何 `uv` 操作只在 `/root/projects`，禁在 `/mnt/c` 上執行 `uv`**（PC-017 reparse-point 污染根因）。在 WSL 內對 `/mnt/c/IT_Projects/mailattic/.venv`（即 Windows 開發 venv）跑 `uv sync` / `uv run` 會種進 Linux-only 的 `lib64` reparse point，被 Windows file lock 卡住，使隔日 Windows 端 `uv` 操作（含每日同步若誤用 `uv run`）silent 失敗。任何 WSL 上的 `uv sync` / `uv run` / venv rebuild **一律**在 ext4 mirror `/root/projects/mailattic` 上做，絕不在 `/mnt/c` mount 上做。每日同步排程本身已改呼叫 Windows-native 全域 `bes`（不再 `uv run`），不碰任何 venv；此禁令守的是手動 WSL 操作不要再生污染向量。背景見 `harden-sync-scheduling` change 與 PC-017。

### Sync 標準命令

```bash
# 1. 把 .sh 腳本寫到 work-tmp/（gitignored）
# 2. 從 Git Bash / Claude Bash tool 跑：
MSYS_NO_PATHCONV=1 wsl -d Ubuntu-24.04 -- bash /mnt/c/IT_Projects/mailattic/work-tmp/sync-XXX.sh
```

範本見 `work-tmp/sync-change-a.sh`（個別檔同步）、`work-tmp/sync-full-src.sh`（package 全量 mirror）。

## 陷阱：python deps drift

WSL `.venv` 是 May 25 設的；之後 `pyproject.toml` 加新 dependency（例：`requests` for `archive_scrape.py`）後 WSL .venv 不會自動同步。症狀：`ModuleNotFoundError: No module named 'requests'`。

修法（按嚴重度遞增）：
- (a) Smoke / ad-hoc：避開受影響的 entry（例：用 `python -c "from storage import initialize_database"` 取代 `uv run bes init-db`）— 不碰 `.venv`
- (b) 開發測試：WSL 跑 `cd /root/projects/mailattic && uv sync` 把 deps 對齊
- (c) 完全 rebuild：刪 `.venv` 後 `uv sync`（注意 PC-017 `.venv/lib64` reparse-point lock，必要時跑 `scripts/rebuild-venv.ps1`）

## .env 與 credentials

| File | Path | 用途 |
|---|---|---|
| IMAP credentials | `.env.sean3808`（repo 根） | `imap_runtime.load_env_file` 載入 |
| 範本 | `.env.sean3808.example` | 入 git，新環境參考 |
| Required keys | `IMAP_HOST`, `IMAP_PORT`, `IMAP_USER`, `IMAP_PASSWORD`, `IMAP_ACCOUNT_NAME` | 缺任一 `validate_sync_environment` 會 raise ValueError |
| Native IMAP security | `IMAP_SECURITY=tls`（省略時的預設）或明示 `plain` | `plain` 不加密帳密與郵件內容，只能用於受信任網路或受保護 tunnel；設定只跟隨所選 `--env-file`，不會成為 process-global 狀態 |

當前 `IMAP_ACCOUNT_NAME=sean3808`（決定 maildir 子目錄結構）。

## work-tmp/ 腳本清單（gitignored，用完可刪）

| 腳本 | 用途 | 何時用 |
|---|---|---|
| `sync-change-a.sh` | sync 一組指定 source / test 檔 W→WSL | 開發 change，需推給 WSL smoke 時 |
| `sync-full-src.sh` | mirror 整個 `src/mailattic/*.py` + `scripts/` | WSL 落後超過幾天、抓不到某 module |

未來若高頻使用，promote 到 `scripts/` + arg-parameterize。

## Cross-reference

- **PC-026**：WSL → /mnt/c 禁止直寫（不看檔案數量），必走 robocopy 從 Windows 端拉
- **PC-038**：Git Bash → wsl args 必加 `MSYS_NO_PATHCONV=1`
- **PC-041**：腳本內含 `export PATH=/root/.local/bin:$PATH` 必須寫進 .sh 檔，不可 inline 在 `bash -c '...'`（Git Bash outer shell 會展開 `(x86)` paren 字元炸 syntax）
- **PC-017** / `scripts/rebuild-venv.ps1`：`.venv/lib64` reparse-point file lock 卡 uv sync 的修法

## 已知陷阱（2026-10-23 自 lesson-lookup 搬入）

- **`wsl -- bash -c '... pkill -f <pattern> ...'` 可能殺掉自己**：呼叫端的命令列本身含有 pattern，`pkill -f` 會命中它，exit 15 後的清理與複製都不會執行；若命令列其他地方仍含原字串，`[x]xx` 寫法也無效。把殺行程步驟寫進獨立 `.sh`，用 `wsl -- bash /path/script.sh` 執行；或用 `pgrep -f` 列 PID、排除 `$$` 後再 kill，並以 `pgrep -fc` 驗證剩餘數。若 pattern 不出現在呼叫端命令列（例如以 PID 殺），不適用。 `[mailattic 2026-11]`

<!-- from lesson-lookup/wsl -->
- **WSL `rsync` / 大量小檔寫入 `/mnt/<drive>` 會把 Windows 儲存控制器壓出 timeout/reset，整顆硬碟短暫消失**：I/O path（Linux → drvfs → NTFS → Intel RST/VMD → SATA）對 metadata-heavy 寫入開銷大，觸發 `iaStorVD` Event 129 reset + `disk` 51 + `Ntfs` 50/141（delayed write failure）；BIOS 一度看不到 SSD（需完整斷電恢復），chkdsk 卻顯示 NTFS 正常 = 控制器層 timeout 非 FS 損毀。修法：(1) WSL→Windows 大量搬遷一律 Windows-native `robocopy SRC DST /E /Z /R:2 /W:2 /MT:8`（不要激進值）；(2) WSL 來源先 `tar -czf` 打包成單一檔；(3) 開發目錄要嘛全 WSL ext4 要嘛全 Windows，不混合 heavy-write 跨邊界。判準：寫入端在 WSL + 目的地 `/mnt/<drive>` → 禁 rsync，不看檔案數量。退場：同碟再現三組 Event signature → SSD 直接退場。 `[host-maintenance 2026-05; jean-wan-mail-platform 2026-05]`

<!-- from lesson-lookup/wsl -->
- **Git Bash 呼叫 wsl.exe 傳 Linux 路徑要 `MSYS_NO_PATHCONV=1`**：MSYS 把 `/mnt/d/...` 自動轉成 Windows 路徑（前綴 Git 安裝目錄）→ wsl 內 bash 報 No such file。`MSYS_NO_PATHCONV=1 wsl -d <distro> -- bash /mnt/d/.../script.sh`。監看迴圈可能因此沉默到逾時，漏報已完成的工作。寫好監看後先用必定存在的檔案測一次能否觸發。 `[jean-wan-mail-platform 2026-05; mailattic 2026-11]`

<!-- from lesson-lookup/wsl -->
- **`.venv/lib64` 是 wsl 建的 NTFS reparse point，會被 Windows file lock 卡住刪不掉**：症狀：venv 半毀（剩 lib64 + pyvenv.cfg）、`uv sync` 噴 `存取被拒 (os error 5)`。修法：用 .NET API 拆 reparse point（`[System.IO.Directory]::Delete($path, $false)`，**不可** `Remove-Item -Recurse`——會嘗試遞迴進 target）再刪 .venv 重建（jean-wan 有現成 `scripts/rebuild-venv.ps1`，Claude Code Bash 可直接跑）。預防：同一 venv 別混用 wsl uv 與 Windows uv。 `[jean-wan-mail-platform 2026-05]`

- **WSL 讀寫大檔（數十 GB 的 PST、`cp`、`readpst`）時，WSL 的 page cache 會吃掉 Windows 主機記憶體**：WSL 裡 `free` 看起來還有十幾 GB 可用（都是 buff/cache），Windows 端可用記憶體卻掉到 1 GB 多，Claude Code 因系統記憶體不足回收了閒置中的背景監看任務（被砍的是監看，不是 WSL 工作本身）。處置：長跑 WSL I/O 期間，在等待迴圈裡順手 `echo 1 > /proc/sys/vm/drop_caches`（只丟乾淨快取，無害），實測 Windows 可用記憶體從 1.2 GB 回到 8.4 GB；被回收的背景任務不要自己重開，先向使用者回報。WSL 沒有大檔 I/O、或 Windows 端記憶體充足時不需要。同一段期間不要在主機上同時跑快速測試（PC-267）。 `[mailattic 2026-11]`

- **在 container 裡能跑的程式，WSL 本機不一定有**：native distro 預設沒裝，直接跑報 exit 127。直跑的 script 要先用 `command -v <bin>` 確認；新 distro 的安裝文件列清單。 `[jean-wan-mail-platform 2026-05]`
