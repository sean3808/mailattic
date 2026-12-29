---
name: verify-mailattic
description: 用真實信件驅動工作目錄裡的 bes（CLI）與 bes-mcp，和 Python 標準函式庫讀同一批信的結果比對，證明匯入、查詢、附件、草稿與 MCP 的行為沒有壞。改了 src/ 之後、合併之前使用；只改文件不用。
---

# 驗證 mailattic

使用者介面是 CLI `bes` 與 stdio MCP server `bes-mcp`，沒有常駐程式。每次驗證自己建一個暫存信庫，用完就刪。

## 執行

```powershell
uv sync                                               # 新 worktree 先做一次
uv run python -X utf8 scripts/verify_real_mail.py     # 約半分鐘
```

它從設定檔的 `maildir_root` 複製最新的 300 個信件檔，匯入暫存信庫，再逐項比對。答案來自標準函式庫 `email` 直接讀信件檔，不經過本專案的解析程式。

| 結束碼 | 意思 |
|---|---|
| 0 | 每一項都成立 |
| 1 | 至少一項不成立，看 `FAIL` 那幾行 |
| 2 | 沒跑成（讀不到設定或沒有信）。不算驗證過 |

一項的 `compared` 是 0 也算 `FAIL`：什麼都沒比到，不能當成通過。這時用 `--messages 1000` 多取一些信。

## 先確認環境

結果奇怪時先看這三件：

- `uv run bes --help` 跑得起來。跑不起來先 `uv sync`。
- 設定檔的 `maildir_root` 底下有帳號資料夾，而且裡面有最近的信。同步停了，這裡會是空的。
- `git status --short`：驗證的是工作目錄現在的內容，不是全域安裝的 `bes`。

## 安全

- 腳本清掉所有 `MAILATTIC_*` 環境變數，換成指向暫存信庫的設定檔，所以碰不到正式信庫。
- 寄信設定是假的，指到本機一個沒人聽的埠。腳本只試「應該被拒絕」的寄送，不會寄出任何信。
- 螢幕與證據檔只有檢查名稱和數字。真實信件在執行完就刪；`--keep` 會留下，查完要自己刪掉 `.project-runtime/verify-mailattic/run-*`。
- 可以同時跑好幾個，每次用自己的資料夾。

## 證據

`.project-runtime/verify-mailattic/summary-<時間>-<PID>.json`：commit、結束碼、每項比了幾筆錯幾筆。清理不會刪它。票上只寫檢查名稱與結果。

## 涵蓋的功能

[features/README.md](features/README.md) 列出每個功能怎麼驗，以及**沒涵蓋**什麼。改到沒涵蓋的地方，照那裡寫的另外走一遍。

## 改這支腳本時

加了檢查，就要證明它會報錯：把 `src/mailattic` 複製到 checkout 外，故意改壞一處，用 `PYTHONPATH` 指過去再跑，結束碼要是 1。

出現 `FAIL` 時，先查是 `bes` 錯還是標準答案錯。同一封信可能在兩個資料夾各有一份、內容略有不同，`bes` 只留先看到的那份；`message/rfc822` 附件裡的附件不另外列。
