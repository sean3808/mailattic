# Trigger→Resolution hot

> **本檔每個 session 都會載入**。每格一句；成因、補救步驟、實測細節在 [`trigger-resolution-detail.md`](trigger-resolution-detail.md) 的同一個 `PC-NNN`，一句話不夠用時才讀。
> **寫入方**：session-park 的 promote 流程。`hit_count >= 2` 的候選過 dedup gate 後，完整四欄 append 到 detail 檔，本檔只加精簡的一列。只在改某一類檔案時才會踩到的，寫到那一類的召回點，不佔本檔。
> **已移到召回點，不再升回本檔**：PC-079、PC-096、PC-230、PC-231（`CODING_STANDARDS.md`），PC-074、PC-104（`docs/mcp-server-contract.md`），PC-077、PC-088、PC-133（`AGENTS.md` 的常用指令與 git 規則），PC-091（`AGENTS.md` 的 Environment 指到 detail），PC-270（只留 detail：全域 hook 已擋）。

| Trigger 症狀 | 適用 | 做法 | 不適用 |
|---|---|---|---|
| 長跑命令掛背景仍在中途被砍 | 預估超過 8 分鐘的命令 | 寫一支 runner `.ps1`，以 `Start-Process` 脫離工具管轄，啟動參數整段照 detail 檔 PC-118 抄；完成只認 exit 標記檔 → PC-118 | 8 分鐘內的命令用一般背景執行 |
| `/closeout` gate 紅，訊息含 `VIRTUAL_ENV does not match` 或「Resolved project Python does not exist」 | 失敗的測試自己會再呼叫 `uv` | 用 launcher 對同一測試取證，綠即 runner 環境 artifact → PC-168 | 失敗測試本身不呼叫 `uv` |
| `git merge-base --is-ancestor <branch> origin/main` 對每支分支都非零 | 本 repo（squash-only）判斷分支併了沒 | 看 upstream 是否 `[gone]`；或三點 diff 取檔名、再雙點比那些檔的內容 → PC-167 | 內容相同不等於可以刪 |
| 請 Sean 以 `!` 代跑的指令報 `command not found` 或語法錯誤 | 交給使用者在輸入框打 `! <cmd>` 的指令 | `!` 現在走 PowerShell（2026-10-13 Sean 確認）：`$env:VAR = 'x'; cmd`、雙引號包路徑；`!` 的輸出會標示實際的 shell，對不上就換語法 → PC-177 | 自己用工具跑的命令 |
| 正式 DB 寫入、寄信、`release.ps1` 被 auto mode 擋下 | auto mode；動作屬 real-world transaction | 直接把完整指令（語法照上一列 PC-177）交給 Sean 以 `!` 跑，或請他加 permission rule → PC-210 | 唯讀 probe、dry-run |
| 測試一次冒出一整批與改動無關的 error，或以 `PermissionError [WinError 32]` 收場 | 同一個工作目錄同時有兩個 pytest（常見：背景在跑完整測試，前景又跑一次） | 背景有測試在跑時前景只做唯讀的事；等它結束再跑，並行的那兩次結果都不算數 → PC-227 | 不同工作目錄各跑各的 |
| 證明「只讀正式信庫」時，旁邊多出或改了 `-wal`／`-shm` | WAL 模式資料庫，含 `mode=ro` 唯讀開啟 | 唯讀開啟也會建出這兩個檔：看主檔大小與修改時間，`-wal` 非空才算寫入，`-shm` 不當證據；不要去刪它們 → PC-169 | 非 WAL 模式 |
| 守門類改動的跨模型審查每輪都答得出「還能怎麼繞過」 | 送審的是守門類改動，審查沒拿到威脅模型 | 第 1 輪就附 [D-20260908-1](../decisions/D-20260908-1-guards-defend-confused-deputy-not-deliberate-collision.md)、該票的 principal／deputy 劃線、已接受的殘留風險、不在審查範圍的設計 → PC-204 | 判準內側找到的問題照修 |
