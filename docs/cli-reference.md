# `bes` CLI 參考（穩定面）

> 這份列「已 merge 到 main 並穩定的子命令」。in-progress change 的子命令在該 change 的 issue / PR 內描述，不寫這裡 — 避免 doc 與 branch HEAD 漂移。
>
> 權威 flag 列表以 `uv run bes <cmd> --help` 為準；這份只列**用途**與**主要 flag**，以及 grep 不到的**行為契約**。
>
> **沒有 CHANGELOG.md（刻意）**：現狀能力以 skill + `bes <cmd> --help` 為正典；變更史查 PR / `git log`（該決策當時指定為變更史正典的 change archive 不隨本 repo 帶出）。理由見 [D-20260609-1](decisions/D-20260609-1-no-changelog-file.md)。

## 子命令表

| 子命令 | 用途 | 主要 flag |
|---|---|---|
| `skill-path` | 印出這個 `bes` 的 `mailattic` agent skill 資料夾（絕對路徑）。安裝版是套件裡的副本，重裝後路徑不變；editable 安裝印 repo 的 `skills/mailattic/`。不需要信庫與設定；資料夾不在時 exit 1 | （無） |
| `init-db` | 建 schema（首次部署或新 DB） | `--database <path>` |
| `import` | 透過已啟動 Outlook profile 的 recipient table，從已掛載 PST 匯入郵件到 DB；或用 `--maildir` 從本機 maildir 匯入（不需 Outlook / readpst） | `--file <file>`（可重複）/ `--directory <dir>`（可重複）/ `--maildir <account-root>` / `--account-email <addr>` / `--database <path>` / `--attachment-root <path>` / `--json` |
| `search` | FTS5 + 結構化欄位混合查詢；`--full-body --json` 時升級成 ingestion-grade 輸出；`--json` 每筆帶 RFC `message_id`（沒有的信為 `null`）；零筆時 stderr 顯示最後成功同步時間及同步狀態警告，結果被 `--limit` 截斷時顯示提示 | `--keyword` / `--sender` / `--recipient` / `--sender-domain` / `--recipient-domain` / `--participants-domain` / `--from-date` / `--to-date` / `--attachment-name` / `--limit N` / `--json` / `--full-body` |
| `attachments` | 附件優先查詢／匯出：一列一附件，支援檔名/副檔名/domain/date filter；加 `--copy-to` 走 CAS 匯出 | `--message <db_id>` / `--name-contains` / `--ext` / `--participants-domain` / `--sender-domain` / `--recipient-domain` / `--from-date` / `--to-date` / `--dedupe content-hash` / `--copy-to <dir>` / `--overwrite` / `--skip-existing` / `--json` / `--attachment-root` / `--new-inline-images`（需 `--message`） |
| `show` | 取單封信完整內容（subject / body / recipients / attachments）；`--format text` 開頭印 `Message-ID:`（沒有的信不印該行）；`--format text --new-only` 僅保留新內容（去除引用歷史；支援置頂回覆、下方回覆與夾敘回覆）；保守 fallback：無法識別邊界時回傳全文不截斷 | `<message_id>` / `--format raw\|json\|text` / `--json` (alias) / `--new-only`（僅 `--format text` 有效；搭配 `raw`/`json` exit 非 0） |
| `export-original` | 從原始來源取出原信（PST 經 Outlook 另存 `.msg`，IMAP 伺服器抓取 `.eml`），寫成檔案供 Outlook 打開核對表格與原始呈現；兩邊皆找不到時回報主旨、寄件人與日期，不報錯了事 | `<identifier>` / `--copy-to <dir>` / `--overwrite` / `--skip-existing` / `--json` / `--database <path>` |
| `thread` | 重建同 thread 全部信件按時序排（走 in_reply_to + references_header）；`--format text --new-only` 每封只保留新內容；保守 fallback 同上 | `<message_id_or_db_id>` / `--format raw\|json\|text` / `--new-only` |
| `sync-imap` | 從 IMAP server 增量同步（每日排程與手動同步都走這支） | `--account <name>` / `--database <path>` / `--folder <name>` / `--allow-bulk-fetch`（搭配 `--folder`，放行被大量保護擋下的資料夾，見下節）/ `--full-resync`（見下節）/ `--pre-task`（caller 任務前主動同步，含 15 分鐘最小間隔閘門：距上次同步 < 15min 則 skip，避免連續任務 burst sync；上次若失敗，skip 輸出會帶 `last sync failed`；之後有 run 沒記到完成帶 `last sync did not complete`；狀態讀不到帶 `last sync status unknown`；另一個同步正在跑時不看 15 分鐘閘門，回報進行中，見下節）/ `--json`（僅搭配 `--pre-task`：以 JSON 輸出結果；未帶 `--pre-task` 時 exit 2） |
| `draft-reply` | 對 DB 內某封信產生 **reply-all** 草稿（原寄件人非自己時進 To + 原 To/CC 去重排自己、In-Reply-To + References 接續、bracketed Message-ID、BCC 寄件人自己），寫 `.eml` 到 `outbound/drafts/`，預設只產不送；stdout 印 draft_id / From / Subject / To / Cc / Bcc / Message-ID / 附件（名稱與位元組數）/ `fingerprint:`（草稿 `.eml` 全 bytes 的 SHA-256，供呈審後寄出用）/ `Quote:`（`original message (cleaned)` = HTML 部分引用從 IMAP 即時取回、清洗過的原信 HTML；`stored text (<原因>)` = 退回引用存檔文字，下一行 `Quote notice:` 給使用者看的說明） | `<message_id>` / `--body-from <file>` / `--attach <path>`（可重複）/ `--subject <text>`（選填，原樣取代預設的「Re: 原主旨」，不影響 thread header）/ `--env-file <smtp-settings-path>`（選填，解析順序見下方「outbound 發信運維前提」）|
| `draft-new` | 產生不錨定既有郵件的**新信草稿**（fresh Message-ID、無 In-Reply-To / References、From 依寄件帳號、BCC 寄件人自己），寫 `.eml` 到 `outbound/drafts/`，預設只產不送；stdout 印 draft_id / From / Subject / To / Cc / Bcc / Message-ID / 附件（名稱與位元組數）/ `fingerprint:` / Recipient check（標記每位 To/Cc/Bcc 地址為 seen、never seen 或 never seen (domain seen)） | `--to <addr>`（必填，可重複）/ `--subject <text>`（必填，非空白單行）/ `--body-from <file>`（必填）/ `--cc <addr>`（可重複）/ `--bcc <addr>`（可重複）/ `--attach <path>`（可重複）/ `--database <path>` / `--env-file <smtp-settings-path>`（選填）|
| `show-draft` | 唯讀顯示已存草稿的標頭、附件、內文與 fingerprint，供寄送前審閱 | `<draft_id>` / `--database <path>`（選填，依序使用指定路徑、`MAILATTIC_DB`、config 的 `database`） |
| `send-draft` | 經 SMTP submission 送出草稿，只認 `outbound/drafts/` 裡的草稿；`<draft_id>` 含英數與連字號以外的字元（例如帶路徑）就拒寄、不寫 marker、exit 1（`#236`）。授權（契約 #2）二擇一：`--fingerprint <sha>`（使用者看過草稿並說寄之後帶上；與當下草稿不符即拒寄、不寫 marker；不跳提示），或不帶指紋在**真 TTY** 輸入非空 typed confirmation。兩者皆無（例：agent shell 工具、Claude Code 的 `!`）拒寄並列出兩條出路；指紋以外沒有非互動 send flag。送出 Bcc 不上線但 envelope 含自己；盡力寫一列 `pst_source='outbound-bes'` 紀錄到 DB（若有附件一併寫入附件庫與 DB 附件列），寫入失敗時信已寄出、不可重寄，stderr 印出 `Record warning:` 與 draft_id、message_id，結果的警告欄位為 `record_warning`；草稿摘要含 From。SMTP 在 RCPT 階段拒了部分收件人（`#224`）：stdout `Partially sent: message_id=...`、stderr 列被拒地址與 code/reason、**exit 3**；信已寄出、marker 為 `sent`（記下 refused），不可整封重寄；全部被拒仍是 exit 1 拒寄。伺服器已接受 DATA 但結束連線（QUIT）失敗（`#230`）：照常印 `Sent: message_id=...`、**exit 0**，stderr 多一行 `SMTP close failed after accept: ...`；信已寄出並記為 `sent`，不可重寄。marker 停在 `sending`（上次寄送沒走完）時拒寄，訊息帶 marker 路徑與處理步驟（同 `list-drafts` 列）；SMTP 登入被拒時訊息明說信沒寄出（`#304`） | `<draft_id>` / `--fingerprint <sha256>` / `--env-file <smtp-settings-path>`（選填）|
| `send-batch` | 單次授權後依序批次送出多個草稿（per-draft 失敗隔離；send-once marker 狀態機沿用 `send-draft` 契約；`<draft_id>` 的格式限制相同，不合的只拒該封）。每個參數寫成 `<draft_id>=<fingerprint>`（全部帶或全部不帶；逐封驗，不符只拒該封、其餘照寄、不跳提示），或全不帶改走單次 TTY 授權。摘要含 From，並對 From/Subject/收件人/附件名/draft_id 做 terminal-safe escaping（中和 ANSI 控制字元、保留 CJK），且顯示的收件者集合＝實際 SMTP envelope 集合。本機紀錄盡力寫入，失敗仍為已寄出，stderr 印出 `Record warning:` 與 draft_id、message_id，該筆結果帶 `record_warning`；不可重寄。逐封 outcome：`sent` / `partial`（已寄出但部分收件人被 SMTP 拒收，`#224`；stderr 列 `Partial:` 與被拒地址 code/reason，整體 exit 1，不可整封重寄）/ `skipped`（`sending` 的 reason 帶 marker 路徑與處理步驟，`#304`）/ `failed`（DATA 已接受但收尾 QUIT 失敗仍算 `sent`，stderr 另印 `SMTP close failed after accept`，`#230`） | `<draft_id[=sha256] ...>` / `--database <path>` / `--env-file <smtp-settings-path>`（選填）|
| `list-drafts` | 列出 `outbound/drafts/` 待送草稿（draft_id / 收件人 / 主旨 / 建立時間）；已送草稿留檔標記不再列為待送；寄送失敗後停在 `sending` 的草稿多帶 `status: sending`、marker 路徑與處理步驟（`--json` 的鍵為 `status` / `marker_path` / `next_step`）。處理原則：信可能已寄給部分或全部收件人、也可能還在寄；只有確定沒有寄送還在跑、且沒有任何一位 To/Cc/Bcc 收到，才刪 marker 重寄，任一人收到或不確定就保留 marker、不重寄 | `--database <path>`、`--json` |
| `contact-history` | 對單一聯絡人 email 或公司網域的歷年往來**聚合摘要**（時間跨度 / 收發比例 / 聯絡窗口清單 / 附件概覽），輸出單一摘要物件供 AI agent 消費；direction 由 self-address 判定、contacts 排除 bcc 與 self；`total_messages = inbound_count + outbound_count + unknown_count`，寄件人缺漏或空白的信計入 `unknown_count`、不算 inbound | `--contact <email>` 與 `--domain <domain>`（互斥擇一必填）/ `--from-date` / `--to-date`（舊拼法 `--date-from` / `--date-to` 仍可作為別名；同一界限的兩種拼法若同時給定不同文字，以退出碼 2 報錯；ISO-8601 日期、`YYYY-M-D` 或 ISO-8601 timestamp；不帶時差視為 Asia/Taipei）/ `--format table\|json`（table 預設＝TOON）/ `--attachments-limit N`（預設 20）/ `--database <path>` |
| `identity` | 宣告哪些 email 地址是「我」（`add` / `remove` / `list`，皆輸出 JSON）。集合存 `self_addresses` 表，是 CLI / MCP / Python API 共用的單一來源；**集合為空就是未宣告，程式碼沒有內建地址可退**（`#268`）：未宣告時沒有信會被判成自己寄的，`draft-reply` 讀不到寄件設定時也擬不出草稿。`list` 的 `source` 欄是 `database`（已宣告）或 `unset`（未宣告，`addresses` 為空） | `identity add <email>` / `identity remove <email>` / `identity list` / `--database <path>` |
| `db backup` | 為 WAL 模式 live DB 產**一致性快照單檔**（`sqlite3.Connection.backup()`，非複製 .db）；預設輸出 `<db_dir>/backups/<timestamp>.db`；temp→atomic rename、拒覆寫既有、拒 output==source、設 busy_timeout 容忍並行 sync | `--database <path>` / `--output <path>` |
| `db doctor` | 低成本健檢：`PRAGMA integrity_check` / `quick_check` / `journal_mode` / `foreign_key_check`；另印 `unresolved_attachment_failures: <N>`（`ingest_failures` 裡未解決的附件失敗，含沒有檔名與大小的舊紀錄；其下逐筆列 `id=` / 信的 locator / 檔名 / 大小，全部列出，供逐筆放棄；沒有 `ingest_failures` 附件欄位的舊資料庫也如實列出，且不會被改寫）與 `quarantined_mail: <N>`（隔離區根目錄下所有 `.eml` 檔數，不論資料夾形狀）。**任一問題或未解決筆數 > 0 → exit 1**（既有慣例：有發現就非 0；無法執行 exit 2）；隔離區信件數只是資訊、不影響 exit code | `--database <path>` / `--quarantine-root <path>`（預設是資料庫旁的 `.mailattic-work/quarantine/<資料庫檔名>/`，跟著資料庫走）|
| `db abandon-attachment-failure` | 人工放棄一筆修不回來的附件失敗（`#256`；系統從不自動放棄）：標記已放棄並記理由與時間，之後不再重試、不再計入 doctor；該信在隔離區的原始檔，於沒有其他未解決失敗時刪除（還有則保留）。**破壞性**，比照 `db prune-cas`：真 TTY 輸入 `yes`，或帶 `--yes`；非互動又沒帶 `--yes` 則拒絕 exit 1、資料庫與隔離區不動。確認前會先列出將被刪除的隔離區檔案路徑。id 不存在、已解決或 `--reason` 空白 exit 2（兩種各有獨立訊息） | `--id <ingest_failures id>`（見 `db doctor`）/ `--reason <text>` / `--yes` / `--database <path>` / `--quarantine-root <path>`（預設值同 `db doctor`，跟著資料庫走） |
| `db verify-cas` | 驗證附件 CAS 完整性：重算每檔 SHA-256 與檔名 hash 比對，印 total/ok/bad/mismatched/read_error/non_cas，將損壞附件（bad files）與不符 CAS 形狀的非附件檔（non-CAS files）分開回報；另對帳 DB 所有非 NULL `storage_path` 引用是否存在於 CAS（只查存在、不讀 payload；印 referenced/missing_refs 與缺檔的 attachment_id/db_id/path）；唯讀、有壞檔、非 CAS 檔或缺檔 exit 1、DB 不存在 exit 2；跨平台 | `--attachment-root <path>` |
| `db prune-cas` | 刪除 CAS 驗證標記的壞檔；僅刪除符合 CAS 形狀但內容雜湊不符的壞檔；若根目錄存在非 CAS 檔則拒絕執行 exit 1，絕不刪除資料庫或非附件檔。**破壞性**，要求顯式確認（非 TTY 且無 `--yes` 則拒絕刪除 exit 1） | `--attachment-root <path>` / `--yes` |
| `rebuild` | 災難復原**深層 fallback** 編排（DB 連同所有備份皆失時才用；首選仍是還原 DB 備份＝restore）。phase-based：preflight guard（擋 /mnt、驗 PST 存在、**每顆 PST 都掛在執行中的 Outlook**）→ coverage-report → import（PST，走 `import` 的 Outlook 抽取層）→ backfill（IMAP 最近窗口）→ verify-cas → validate。正典程序見 [rebuild-db-from-pst.md](rebuild-db-from-pst.md) | `--all`（不加 `--resume` 即新的一輪，重寫 checkpoint）/ `--resume`（先核對 checkpoint 與 stage DB / `--pst` 同輪，不符 exit 1 並印復原動作；一律重跑 preflight）/ `<phase>` / `--work-dir <path>` / `--pst <file>`（多值）|

## `bes --version`

印出這個 `bes` 是哪一次建出來的，只印一行。不需要 git、網路、信庫或設定，`MAILATTIC_READONLY=1` 時也能用。

| 輸出 | 意思 |
|---|---|
| `bes-v2026.07.18.1` | 正式發行的編號；或用安裝腳本從乾淨、正好在該 tag 上的 checkout 裝的 |
| `unreleased (commit <sha>)` | 用安裝腳本裝的未發行版本 |
| `unreleased (commit <sha>, uncommitted changes)` | 同上，建置時 working tree 有未提交或未追蹤的檔 |
| `unreleased (no build record)` | 建置時沒有給編號：`uv run bes`（working tree）、直接 `uv build` 等 |

編號在建置時寫進安裝檔，來源見 [global-install-and-release.md](global-install-and-release.md#版本編號)。

## 唯讀開關 `MAILATTIC_READONLY`（公開 `#260`）

評測或試驗時要求 agent「只讀信庫」，就在它的環境設 `MAILATTIC_READONLY=1`：`bes` 只准下表的查詢指令，其餘一律拒絕。沒設這個變數時，行為不變。

| 放行 | 拒絕 |
|---|---|
| `search`、`attachments`（含 `--copy-to`）、`show`、`thread`、`contact-history`、`show-draft`、`list-drafts`、`identity list`、`skill-path` | 其餘全部，含 `--dry-run`、`export-original`（會連伺服器或 Outlook）與 `db` 底下的每個指令 |

- 放行的條件：不改信庫、附件庫與草稿，也不連郵件伺服器或 Outlook。清單是 `cli.py` 的 `_READONLY_COMMANDS`；新指令沒列進去就會被拒絕。
- 被拒時 exit 2，原因寫到 stderr，stdout 不輸出（帶 `--json` 也一樣）。拒絕發生在開檔、連線與寫入之前。
- 值只認 `1`。其他值（含空字串、`0`）一律報錯 exit 2，查詢指令也不跑；要關掉就移除變數。
- `attachments --copy-to` 的目的地若在附件庫或草稿資料夾（`outbound/drafts`、`outbound/mcp-drafts`）裡面，一樣拒絕，不建任何檔案或資料夾；`..`、捷徑連結（symlink、junction）會先解開再判斷。其他目的地照常匯出。
- `--help` 與不帶子指令時印的說明不受影響。
- **管不到的範圍**：Python API、MCP server、不經 `bes` 的 skill 腳本（例如 `find-cross-filter.py`）。執行者自己能取消變數，所以這是防誤用，不是防惡意的安全邊界。

## `sync-imap` 附件重試與三個計數（`#255`）

每次同步**開頭**（連線之前），對 `ingest_failures` 裡仍開著的附件失敗（`resolved_at IS NULL`）、且原始信還在本機 maildir 暫存區的信重試一次；只讀本機檔案、不連線。補回規則：只補目前是空的附件列，且檔名與位元組數都要對上帳上記的那筆；已完整的列與歷史上沒有失敗紀錄的空 placeholder 不動。重試失敗不停同步、不影響 watermark 與 exit code（契約 #5）。輸出多一行，三個計數各自獨立：

```text
attachment-retry: <N> recovered, <N> still failing, <N> source missing
```

- `recovered`：這次補回成功（對應紀錄標為已解決）。
- `still failing`：原始信在，但仍補不回（每次重試都會再算一次）。
- `source missing`：原始信已不在本機（既不在暫存區也不在隔離區）。`bes` 或 MCP 寄出的信，原始信是留存的草稿：兩個草稿目錄（`outbound/drafts/`、`outbound/mcp-drafts/`）都沒有才算。兩邊有同一個編號時以 Message-ID 認是哪一封，認不出來算 `still failing`（`#236`）。

`#256`：清理七天暫存時，只要同一個位置還有任何未解決的附件失敗（`db doctor` 列為未解決的那一組，有沒有檔名都算），信的原始檔改搬進隔離區（預設 `<資料庫目錄>/.mailattic-work/quarantine/<資料庫檔名>/`，跟著資料庫走）而不刪除；認不出資料夾的原始檔一律留在暫存區不刪。重試也從隔離區找原始信，補回後交給同一條規則判斷放不放行。隔離區檔案只在補回成功或人工放棄、且該位置已無未解決失敗時刪除；失敗被別條路徑解決的信不會被自動清掉，會留在 `db doctor` 的 `quarantined_mail` 數裡。搬移或清理失敗不停同步、不影響 watermark 與 exit code（契約 #5）。放棄時，只要任何帳號對同一個位置的信還有未解決的失敗，該位置的隔離檔一律不刪（帳上記的是信箱地址、隔離區記的是帳號目錄名，兩者對不起來）；寧可多留，不誤刪。資料庫搬家或改名後，新位置看不到舊的隔離區，需連同目錄一起搬。

JSON 結果（`--pre-task` 與 log 之外的程式介面）對應欄位 `attachments_recovered` / `attachments_still_failing` / `attachments_source_missing`。

已知行為（`#274`，Sean 2026-10-13 接受，不另外修）：

- 完全解不開的附件，帳上沒有位元組數，日後即使變得可解也補不回，每次同步都算進 `still failing`；出口是 `db abandon-attachment-failure` 人工放棄。
- 檔名或位元組數對不上帳上那筆時不補（2026-10-09 裁決）；重新抽出的檔案仍留在附件儲存區，沒有任何信引用它。
- 只有 IMAP 同步會自動重試；PST 等檔案匯入留下的附件失敗不在重試範圍內。
- 同一封信裡檔名與位元組數都相同的兩個附件，帳上分不開，計數時算一個。

## `sync-imap` 大量保護與 `--full-resync`（`#189`）

- 被大量保護擋下的資料夾用 `bes sync-imap --folder <name> --allow-bulk-fetch` 放行，執行前先把封數報給 Sean。只放行指名的資料夾，不清任何資料夾的進度。沒帶 `--folder`，或併用 `--full-resync`、`--pre-task`，以用法錯誤（exit 2）結束。
- `--full-resync` 會重走整個信箱，在這個資料量下以小時計，不是被擋資料夾的出口。確認前會先印出要重走的資料夾數與封數；算不出來就非零結束，不清任何進度。
- `--full-resync --folder <name>` 只限制這一次同步哪些資料夾，仍會清除**所有**資料夾的進度。

## `sync-imap` 同一時間只准一個寫入中的同步（`#191`）

- 兩個會寫入的同步只要共用同一個信庫或同一個進度鏡像（`<maildir>/<account>/.imap_watermarks.json`），就不能同時跑；兩者都不同則互不影響。`--dry-run` 不受影響。
- 鎖是作業系統的 advisory lock，鎖在 `<信庫檔名>.sync-lock` 與 `.imap_watermarks.json.lock` 上。行程結束（含被強制終止）就自動放開；殘留的鎖檔不會擋下一次同步，不用刪。
- 後到的同步不排隊（鎖被占用時最多重試 0.4 秒，吸收 `--pre-task` 瞬間的檢查）就結束：exit 0，訊息 `another sync is running, started <時間>; archive may not be current`（讀不到開始時間就省略）。它不寫 `sync_state` 與 log、不動鏡像與 maildir、不連 IMAP。
- `--pre-task --json` 回 `status: skipped`、`last_sync_failed: true`、`last_sync_exit_code: null`、`last_sync_failure_stage: in_progress`，鍵與其他 `skipped` 結果相同；沒有更早的紀錄時 `last_sync_at` 與 `elapsed_seconds` 為 `null`。
- `--full-resync` 在詢問確認之前就以非零結束，進度鏡像不變；自己執行時，鎖從詢問之前持有到同步結束。
- 鎖檔建不起來或打不開時以非零結束，不會不上鎖照跑。
- Python API：`run_sync_imap` 丟 `mailattic.imap_state.SyncInProgressError`。
- 舊版 `bes`（沒有這把鎖）與新版同時跑仍會互撞。

## 信庫有多新：只看信庫自己的紀錄（`#241`）

- `--pre-task` 的 15 分鐘閘門與 `search` 0 筆時的 stderr 那一行，都由 `query.read_sync_freshness` 回答，依據只有這個信庫的 `sync_state`（欄位見 [db-schema.md](db-schema.md)）。還原備份或換掉信庫檔，答案就跟著那個檔走。同步 log 只給人看，程式不解析。
- **算成功**：exit 0 的同步，包含只同步一個資料夾的 `--folder`；所以 `--folder` 成功一次，也會蓋掉先前全信箱同步的失敗標示。**不算成功**：任何資料夾失敗（停在某封 UID、被大量保護擋下、資料夾名讀不出來）、連不上伺服器、中斷、還在跑。
- 閘門從「最近一次有結束的同步」起算，失敗的也算，並以 `last_sync_failed: true` 標示；0 筆那一行的時間只取最近一次成功。
- 沒有成功紀錄就說沒有，不拿別的時間代替。**升級到有 `#241` 的版本後**，既有信庫的新欄位是空的：0 筆搜尋的時間顯示 `never recorded`，後面接的話看舊紀錄——上次成功接 `no successful sync recorded`，失敗接 `last sync failed`，沒結束接 `last sync did not complete`；第一次 `--pre-task` 會多同步一次（15 分鐘內剛失敗過的除外，照樣跳過並標示失敗），成功後恢復正常。
- 舊版 `bes` 同步同一個信庫時不會寫新欄位，所以它的成功不算數，新版只會把信庫判得更舊，也清不掉新版先前記下的失敗，要等新版自己同步成功一次；它的失敗與中斷照樣看得到，但沒有失敗原因。
- 信庫檔存在但讀不出來時，當成不知道時間：`--pre-task` 直接去同步，同步不了就以 exit 1 結束。這時 JSON 除了同步結果，還帶 `last_sync_failed` 等四個欄位，說明同步之後的狀態：同步失敗就是那次失敗的階段與訊息，沒失敗但紀錄仍讀不出來就是 `state_unreadable`。
- 紀錄的時間比現在晚超過 5 秒（時鐘調過）不算新鮮，`--pre-task` 會再同步一次。
- **限制**：同步開始時信庫被別的程式鎖住，紀錄會在結束時補寫；如果到結束還是鎖著，這次同步就不會留在信庫裡，下一次 `--pre-task` 與 0 筆搜尋看到的仍是更早的狀態。這時只有 stderr 的警告與同步 log 有這次的紀錄。另一種情況：開始時紀錄寫不進去，接著連資料夾清單都取不到，這次會以非零結束，但信庫與同步 log 都不會有紀錄。

## `sync-imap` transport security

Windows-native IMAP sync 從這次指定的 `--env-file` 讀取 `IMAP_SECURITY`：省略或設為 `tls` 時走 implicit TLS（`IMAP4_SSL`，既有預設）；只有明示 `plain` 時才走未加密 IMAP（`IMAP4`，通常搭配 `IMAP_PORT=143`）。未知值會在連線前直接報設定錯誤。這是 mailbox env-file scope 的 sync 設定，不讀取 process-global fallback，也不改變 outbound 寄件備份 APPEND 的既有 TLS 行為。

> **安全警告：**`IMAP_SECURITY=plain` 會讓登入帳密與完整郵件內容以明文在網路上傳輸。只可用於受信任的封閉網路或受保護 tunnel；能提供 IMAPS 時一律保留預設 `tls`。

## `import` 行為

- 只支援 Windows + 已啟動且登入 active profile 的 Outlook；每個 `--file` / `--directory` 找到的 PST 必須已由操作者掛載，程式不代為掛載、卸載或修改。**Outlook 未執行時直接拒絕，不代為啟動**（`#181`）—— 舊行為會靜默拉起一個 Outlook，而那個 profile 不一定掛著你要的 PST，於是匯入可能悄悄跑在一個你從未掛載的 profile 上。**但主控台訊息與改動前逐字相同**：`Imported 0 messages (0 duplicates, 1 failures)`，exit 2。說明「Outlook is not running」的那句只落在 `ingest_failures` 的 `error_message`（`error_stage=extract-pst`），要查 DB 才看得到 —— 這是既有錯誤路徑的性質（`ingest` 把 `RuntimeError` 一律計入每來源失敗帳），不是本次改動引入的。
- 收件人真值只取 Outlook recipient table；display-string 不作 fallback。每個 SMTP 地址保持原子值，非 SMTP、無地址與未知角色會明確計帳。
- 每次執行原子寫入 `.project-runtime/recipient-extraction/<run-id>/summary.json`，CLI 顯示實際路徑；訊息失敗、對帳不完整或 summary 寫入失敗皆以非零結束。
- 先跑最小 PST；若推估全庫（數萬封）超過 8 小時，或非 SMTP `addrtype` 超過 5%，停止並回報量測。
- `rebuild` 災難復原編排的 import phase 與本命令走**同一條 Outlook 抽取層**（`#180`），因此災難復原不會退回 readpst 那套損壞的收件人結果；readpst 在 rebuild 只剩 `coverage-report` phase 用得到。操作依 [rebuild-db-from-pst.md](rebuild-db-from-pst.md)。

### `--maildir`（平台中立入口，`#154`）

- `--maildir <account-root>` 逐封走和每日 IMAP sync 相同的解析與寫入（`ingest._persist_extraction_results`；找檔的 `resolve_maildir_sources` + `import_maildir_sources` 只有本命令用），**不另建解析邏輯**：dedup gate、`ingest_failures`、附件 CAS 一律沿用，所以 CLI 匯入與 sync 匯入不會漂開。
- **`<account-root>` 是帳號根目錄，不是散裝 `.eml` 目錄**：它的子目錄才是 folder，每個 folder 底下要有 `cur` / `new` / `tmp`（`<account-root>/<folder>/cur/<message>`）。
- **匯入前會先對帳，對不上就不匯**：掃過你指定的整個目錄，任何看起來像信、卻不在 `cur` / `new` / `tmp` 底下的檔案都會被列出來並以非零結束，錯誤訊息點名是哪些檔（超過 10 個只列前 10 個加總數）。**這是量測不是預測**——不去猜 parser 會讀到什麼，而是數你給的目錄裡有什麼。三種會漏信的形狀（整個目錄散裝、好資料夾旁邊有壞資料夾、同一資料夾內 bucket 旁邊有散裝檔）都由這一條涵蓋。
- **點開頭的檔案不算信**：`.uidvalidity` / `.mbsyncstate` / 本專案的 `.imap_watermarks.json` 是 maildir 的記帳檔，不列入對帳，否則每一棵真實的 mbsync 樹都會被擋下。
- `--account-email` 為必填：它是 `pst_source` 記的來源身分（`imap:<account-email>:<folder>`），留空等於把來源出處丟掉。
- 與 `--directory` / `--file`（PST 路徑）**互斥**，混用直接報錯，不做隱式優先序。
- `--database` 一律顯式指定或走解析順序（flag > `MAILATTIC_DB` > `%APPDATA%\mailattic\config.toml` 或 `MAILATTIC_CONFIG` 指定檔案的 `database`）。**測試與試跑務必傳明確的 `--database` 指向暫存路徑**。
- **exit code 沿用 PST 路徑的同一條規則**：只有「完全沒進任何一封（`imported` 與 `duplicates` 皆為 0）且有失敗」才非零。**已經進了一封、同時有 500 封失敗仍然 exit 0**——那些失敗記在 `ingest_failures`、也出現在 summary 的 `failure_count`，不以整體結束碼表達。這個不對稱是刻意與 PST 入口一致，要改是兩個入口一起改。

**本機 PST 來源**（測試與災難復原重建用；程式碼不寫死，正典清單與程序見 [rebuild-db-from-pst.md](rebuild-db-from-pst.md)）：`%LOCALAPPDATA%\Microsoft\Outlook\` 下的 `archive_2020-2023.pst` / `archive_2024-2025.pst` / `sean3808@mailattic.test.pst`（換機後路徑可能已變）。

## 查詢共通行為

- 查詢指令**不會偷偷建立新的 SQLite 檔案**（DB 不存在就報錯）
- `--limit` 必須是 `0` 以上整數
- sender / recipient / attachment filter 會正確 escape `%` / `_`

## `--keyword` boolean syntax

- `bes search "X"` 等同 `bes search --keyword "X"`，兩個都給會 exit 2；有空白時要加引號
- 支援大寫 `AND` / `OR` / `NOT`、括號分組、雙引號 phrase；例如 `A AND (B OR C OR D)`
- Operator 大小寫敏感：小寫 `and` / `or` / `not` 是 literal term，不是 operator
- CJK 查詢仍會逐字 segment；含 hyphen 的料號請用 phrase quote（例：`'"PEN-100"'`）
- 目前不支援 `*` prefix、column filter、`NEAR`

## 日期 bound 語意（跨所有查詢介面）

一個純日期值代表 **Asia/Taipei 該日整天、兩端 inclusive**（下界 `00:00:00+08:00`、上界 `23:59:59+08:00`）。四個查詢介面（`search`、`attachments`、`contact-history`、`mail_search`）均接受完整 ISO-8601 timestamp（含 `Z` 或 `+HH:MM` 等 offset），帶 offset 者選中該瞬間、**不帶 offset 者解讀為 `Asia/Taipei`，而非機器所在時區**（此為 breaking 變更，原本被當 UTC）；純日期方面皆接受標準 `YYYY-MM-DD`、基本型 `20260721` 與 ISO 週日 `2026-W30-2`，`contact-history` 另外保留 `2026-7-1` 等單數位月日寫法。儲存端沒有 offset 的 `sent_at` 一律解讀為 UTC（best-effort 既定限制）；查詢與檢視的 JSON 輸出（`search`、`show`、`thread`、`attachments` 及 `carrying_messages`）對不帶 offset 的 `sent_at` 補上 `+00:00`（帶 offset 者原樣輸出），並附帶整數秒 `sent_at_epoch`（缺失或無法解析時為 `null`）。完整規則見 [D-20260723-1](decisions/D-20260723-1-taipei-day-date-filter-semantics.md)。

## `search --full-body --json` contract

- 用途：agent / ingestion pipeline 一次取回可直接處理的完整本文與 thread linkage；**不用**再對每個 hit 做 N+1 `bes show`
- JSON-only：未搭配 `--json` 直接 exit 2，避免把全文灌到人類終端
- 額外欄位：`rendered_body_text`、`dedup_key`、`in_reply_to`、`references`、`to`、`cc`、`bcc`
- 預設 `bes search`（未帶 `--full-body`）維持 lightweight summary shape（含 `message_id`，沒有的信為 `null`）；下游要穩定引用 message，優先用 `message_id` 或 `dedup_key`，不是 `id`

## JSON 輸出契約：`search --json` 與 `sync-imap --pre-task --json`（公開 `#283`）

給程式讀的輸出。下面列出的欄位保證存在、型別與意思如表；**沒列出的欄位不保證**。由 `tests/test_cli_json_contract.py` 守住。

規則：

- 新增欄位隨時可以。刪除、改名或改變意思是破壞性變更，PR 加 `breaking-change` 標籤。
- 發行破壞性變更前，維護者先找出自己的呼叫端並改好。
- 其他程式透過 `bes` 取資料，不直接讀資料庫。已知的直接讀取改完以前，被它們讀到的資料表改動也當成破壞性變更處理。

### `search --json`

stdout 是陣列，一封信一個物件；零筆是 `[]`。

| 欄位 | 型別 | 意思 | 何時為 `null` 或空 |
|---|---|---|---|
| `id` | 整數 | 這個信庫內的編號；跨信庫引用用 `message_id` 或 `dedup_key` | 不會 |
| `message_id` | 字串 | RFC `Message-ID` | 信沒有時 `null` |
| `subject` | 字串 | 主旨 | 沒有主旨是 `""`，不是 `null` |
| `sender_name` | 字串 | 寄件人顯示名稱 | 沒有時 `null` |
| `sender_email` | 字串 | 寄件人位址 | 沒有時 `null` |
| `direction` | 字串 | `outbound`（寄件人是自己）或 `inbound` | 沒有寄件人位址時 `null` |
| `sent_at` | 字串 | 寄送時間，ISO 8601 帶 offset | 信沒有時間時 `null` |
| `sent_at_epoch` | 整數 | `sent_at` 的 Unix 秒數 | 信沒有時間時 `null` |
| `attachments` | 陣列 | 附件；每個元素只保證 `attachment_name`（字串） | 沒有附件是 `[]` |

加 `--full-body` 再多下列欄位（不加時不出現）：

| 欄位 | 型別 | 意思 | 何時為 `null` 或空 |
|---|---|---|---|
| `rendered_body_text` | 字串 | 清理過的本文 | 沒有本文是 `""` |
| `dedup_key` | 字串 | 判斷重複信用的鍵 | 不會 |
| `in_reply_to` | 字串 | `In-Reply-To` 標頭原文 | 沒有時 `null` |
| `references` | 字串（不是陣列） | `References` 標頭原文 | 沒有時 `null` |
| `to`、`cc`、`bcc` | 陣列 | 收件人，元素是 `{"name", "email"}` | 沒有收件人是 `[]`；元素的 `name`、`email` 缺的那個是 `null` |

結束碼：

- `0`：成功，零筆或被 `--limit` 截斷也是 `0`（提示寫在 stderr）。
- `2`：用法錯誤、條件不合法或信庫打不開。這時 stdout 不是 JSON（可能是空的，也可能是一行錯誤訊息），先看結束碼再解析。

### `sync-imap --pre-task --json`

stdout 是一個物件。`status` 只有三種值，有哪些欄位由它決定：

| `status` | 意思 | 結束碼 |
|---|---|---|
| `synced` | 這次跑了同步；成不成功看 `exit_code` | 等於 `exit_code`：`0` 成功，`1` 有失敗（可能已收進一部分） |
| `skipped` | 這次沒同步：15 分鐘內已經跑過（成功或失敗），或另一個同步正在跑 | `0`，上次失敗也是 `0` |
| `failed` | 設定或環境有問題，同步沒跑起來 | `1` |

下表的「不出現」是指物件裡沒有那個鍵。**失敗訊息在三種 `status` 用不同的鍵**：`synced` 看 `failure_message`，`skipped` 看 `last_sync_failure_message`，`failed` 看 `error`。

| 欄位 | 型別 | 出現在 | 意思與 `null` |
|---|---|---|---|
| `status` | 字串 | 全部 | 見上表 |
| `exit_code` | 整數 | `synced`、`failed` | 這次的結束碼 |
| `failure_stage` | 字串 | `synced` | 第一個失敗的階段；沒失敗是 `null` |
| `failure_message` | 字串 | `synced` | 這次同步的失敗訊息；沒失敗是 `null` |
| `attachments_recovered`、`attachments_still_failing`、`attachments_source_missing` | 整數 | `synced` | 附件重試的三個計數（見上面附件重試一節） |
| `error` | 字串 | `failed` | 錯誤訊息 |
| `last_sync_at` | 字串 | `synced`、`skipped` | 這次呼叫之前，紀錄裡最近一次同步的結束時間（ISO 8601）；上次沒記到完成或紀錄讀不出來時，是最後一次成功的時間；沒有是 `null` |
| `elapsed_seconds` | 小數 | `skipped` | 距 `last_sync_at` 的秒數；`last_sync_at` 是 `null` 時也是 `null` |
| `last_sync_failed` | 布林 | `skipped`；`synced` 只在同步前讀不出紀錄時 | 上次是否失敗或狀況不明 |
| `last_sync_exit_code` | 整數 | 同上 | 上次的結束碼；狀況不明是 `null` |
| `last_sync_failure_stage` | 字串 | 同上 | 失敗階段，另有 `in_progress`（別的同步正在跑）、`unfinished`（上次沒記到完成）、`state_unreadable`（紀錄讀不出來）；沒失敗是 `null`，舊版留下的失敗紀錄也可能是 `null` |
| `last_sync_failure_message` | 字串 | 同上 | 上次的失敗訊息；沒有時 `null` |

用法錯誤與 `MAILATTIC_READONLY` 拒絕是結束碼 `2`，stdout 沒有 JSON。沒預期到的程式錯誤也可能讓 stdout 沒有 JSON、結束碼非 `0`。

## `attachments` contract

- `--message <db_id>` 只回傳該封信（`messages.id`）夾帶的附件；與既有所有 filter 及 `--copy-to` 為 AND 關係；若 `db_id` 不存在則回傳空結果、exit 0、不匯出任何檔案（filter 語意，非 lookup）
- 一列一附件；輸出同時帶 `attachment_id`、`message_db_id`、穩定引用用的 `rfc_message_id` / `dedup_key`、`sent_at`、`sent_at_epoch`、`exportable`、`carrying_messages`（每筆亦帶 `sent_at`、`sent_at_epoch`）
- 以附件形式轉寄的信（`message/rfc822`）整封算一列附件、可匯出（沒有檔名時以附信主旨加 `.eml` 命名）；其內文不併入外層信的本文與檢索，其內夾帶的附件不另列。退信通知（`multipart/report`）夾帶的原信則維持併入外層本文與檢索、不另立為附件，此為刻意設計以方便依原信內容檢索退信
- 以附件形式轉寄的信在 Outlook 匯入路徑存為 `.msg`，在 RFC/maildir 匯入路徑存為 `.eml`。
- `--copy-to` 只會複製 `storage_path` 非空的列；metadata-only attachment 會逐列回報 `skipped-non-exportable`，不是靜默忽略
- 預設 export 不覆寫；`--overwrite` 覆寫、`--skip-existing` 跳過，兩者同時給會在 copy 前 exit 非 0
- export run 完成後，**只有** `failed > 0` 會讓整體 exit 非 0；`copied` / `skipped-non-exportable` / `skipped-existing` 都不單獨構成失敗
- 內嵌圖片（`#187`）：收信時有記錄、且信裡有內嵌圖片的列多出 `inline` / `in_new_content`（表格多兩欄，JSON 多兩個鍵）；其他列不變。`--new-inline-images` 只取新內容的內嵌圖片（語意見 `--help`），此時 `--json` 輸出是一個物件 `{attachments, skipped_repeated, unmatched, note}`
- `bes show` 讀同一份記錄：`--format text` 在內文後列出新內容的內嵌圖片；`--format json` 一律帶 `inline_image_status`（`recorded_with_images` / `recorded_none` / `not_recorded`）、`inline_boundary_found`、`unmatched_inline_refs`，以及每個附件的 `inline` / `in_new_content` / `inline_order` / `preceding_text` / `follows_attachment_id` / `repeated`。MCP 與 Python API 的 `get_message` / `search_attachments` 不帶這些欄位
- `--participants-domain` / `--recipient-domain` 收件人側走**網域邊界比對**（`recipient_domain_match` SQL 函式，比對 `recipient_search_text`）：只在 `@<domain>` 後面不接網域標籤字元（Unicode letter/digit/底線、hyphen、dot 以外）或到字串結尾時才命中，`acme.com` 不再誤收 `x@acme.com.evil`；packed blob 中段的真收件人（後接 `'` / `;`）仍命中。`@domain` 與 `domain` 等價。這是**查詢面比對邊界**，不代表 parser 已把 packed blob 拆乾淨 —— 那批 legacy blob 的資料正規化見 [D-20260724-1](decisions/D-20260724-1-recipient-domain-boundary-match-option-a.md) 的 Option B follow-up

## `db backup` 運維前提

產出是 **staging 快照、非 DR 終點**（同碟、不自管 retention、不自動外部複製）；快照含完整郵件本文（敏感資料），`--output` 勿指向雲端 / 共享資料夾。理由與 DR 分工見 [D-20260603-2](decisions/D-20260603-2-db-backup-is-staging-not-dr.md)。

## outbound 發信運維前提

- **SMTP 認證**：`draft-reply` / `draft-new` / `send-draft` / `send-batch` 的寄件設定檔依序解析：`--env-file` > `MAILATTIC_SMTP_ENV_FILE`（空字串或全空白視為 unset）> config 的 `smtp_env_file`。檔案須含 `SMTP_HOST`/`SMTP_PORT`/`SMTP_USER`/`SMTP_PASSWORD`；解析出的檔案不存在時在 DB／網路 I/O 前 exit 2 並列出三條出路。檔案在但讀不出寄件帳號時，`draft-reply` 退回 `self_addresses` 表裡唯一的那一筆當 From，零筆或多筆就 exit 2（[D-20261013-1](decisions/D-20261013-1-mcp-draft-from-follows-smtp-account.md)）。不讀 archive-scrape 專用的 `MAIL_SERVER_ENV_PATH`。寄件帳號在 `draft-reply` stdout 與寄出摘要的 `From:` 露出，呈審時可見（[D-20260915-1](decisions/D-20260915-1-smtp-settings-file-resolved-by-bes-with-from-shown-at-review.md)）。TLS 走與既有 IMAP 相同的 legacy SSL context。
- **回覆信字體**（#13）：同一個寄件設定檔可選填 `MAIL_FONT_LATIN`（例 `Aptos`）、`MAIL_FONT_CJK`（例 `微軟正黑體`）、`MAIL_FONT_SIZE`（例 `12pt`，只接受 `pt`／`px`）。有填時 `draft-reply` 與 MCP `mail_draft_reply` 的 HTML 部分套用在回覆內文與引用標頭；引用的原信 HTML 保留原信自己的字體，退回存檔文字時引用也一併套用：英文缺字退 Calibri，中文退 Microsoft JhengHei／PingFang TC，Outlook 桌面版另以 `mso-ascii-font-family`／`mso-hansi-font-family`（英文）與 `mso-fareast-font-family`（中文）分別指定；`MAIL_FONT_LATIN` 要填不含中文字形的西文字體，否則網頁型郵件軟體會讓中文也用它顯示；只填英文或只填中文其中一項時，另一邊也套上這組備援。全都沒填時 HTML 不帶字體，與先前相同；設定檔的 SMTP 設定不完整（擬稿退回 `self_addresses` 當 From）時也不套字體。字體名稱含引號、分號等字元或字級格式不對時，擬稿 exit 2、不產草稿。純文字部分不受影響。
- **bes 不接 LLM**：outbound 只做機械步驟（header 組裝 / SMTP / DB insert / 確認），內文草擬由 caller AI 提供（`--body-from`）。任何讓 bes 自己生內容的 flag 都禁止存在（[D-20260528-1](decisions/D-20260528-1-bes-never-generates-content.md)）。
- **Outlook 寄件可見性靠 APPEND-to-Sent（best-effort）+ BCC-self（兜底）**：SMTP 送出成功後，`send-draft` / `send-batch` 會把 `.eml` APPEND 進 IMAP `寄件備份`（帶 `\Seen`），Outlook 寄件匣才看得到 bes 寄的信（[D-20260714-2](decisions/D-20260714-2-chinese-sent-folder-of-record.md)）。**APPEND 失敗只印 stderr warning，不改寄送結果也不改 exit code** —— 信已經送出去了，把可見性失敗回報成寄送失敗只會誘發重寄。看到 append warning ≠ 信沒寄出。APPEND 前會檢查 `IMAP_USER` 是否等於 SMTP user（不符則跳過 + warning），避免設錯帳號把整封 outbound 副本歸檔進別人信箱。BCC-self 保留為記錄兜底（[D-20260528-2](decisions/D-20260528-2-outbound-visibility-via-bcc-self.md)）。
- **寄送成功的語意**：SMTP 接受 ≠ 最終投遞（仍可能 bounce），也 ≠ 出現在寄件匣（只有 APPEND 成功才可見）。
- **outbound 來源正典是 IMAP `寄件備份` folder**：archive-scrape 排程已停用，程式碼保留供手動 backfill / DR（[D-20260714-1](decisions/D-20260714-1-imap-sent-is-sole-outbound-source.md)）。

## Python API

```python
from mailattic.query import search_messages, SearchFilters, get_message
```

- `SearchFilters(keyword, sender, recipient, sender_domain, recipient_domain, participants_domain, sent_from, sent_to, attachment_name, attachment_ext, message_db_id)` — 全 optional
- `search_messages(filters, full_body=False)` — 預設 lightweight summary；`full_body=True` 加上 `rendered_body_text` / `dedup_key` / thread 欄位 / `to` / `cc` / `bcc`
- `get_message(message_id_or_db_id)` — 完整 body / recipients / attachments

## 已知陷阱（2026-10-23 自 lesson-lookup 搬入）

<!-- from lesson-lookup/mail-sync -->
- **`sync-imap --full-resync` 不能 re-fetch「server 已過 retention」的訊息 — flag 名誤導**：它是「重建 local sync state」不是「重抓所有曾存在的 messages」；retention 過期的信對 IMAP 同步永遠不可達。任何 IMAP 同步工具的 `--full-resync`/`--rebuild` 類 flag，先問「server 現在保留多久」再評估可否重抓。歷史完整保留需 server 端 archive policy 配合。 `[jean-wan-mail-platform 2026-05]`

<!-- from lesson-lookup/mail-sync -->
- **IMAP 資料夾名是 modified UTF-7（RFC 3501），naive utf-8 decode 對 CJK folder 靜默產生 mojibake**：中文資料夾（`寄件備份`）在 LIST 回應是 `&W8RO9lCZTv0-` 形式；utf-8 decode 不報錯、原樣存進 DB 變亂碼。**不會讓 sync 崩**（SELECT/STATUS 用同 wire form round-trip），症狀只在依 folder 名 filter 時現形。修法：LIST 後做 mUTF-7 decode（`&..-` 間是 modified-base64 的 UTF-16BE，`,`→`/`，`&-`=literal `&`）；要 APPEND 到 CJK folder 需反向 encode。伴生事實：server 可能不支援 SPECIAL-USE；中文 locale Outlook 建中文名特殊資料夾。 `[jean-wan-mail-platform 2026-07]`

<!-- from lesson-lookup/mail-sync -->
- **IMAP 增量同步的 per-folder UID watermark 掉一筆，症狀是「那個資料夾整包重抓」而不是「同步壞掉」**——而擋在中間的 bulk guard 會讓它看起來像同步失敗。實例：INBOX 的 watermark 從 `.imap_watermarks.json` 消失，守門判定「watermark 為 None ＝ 全新世代」且待抓 2061 筆超過門檻 500，於是整個 folder 一封都沒進、exit 非零，其餘 8 個資料夾照常同步。診斷順序（先分辨兩種完全不同的成因，處置相反）：(1) 讀 watermark 檔，確認是「該 folder 的 key 不見了」還是「key 還在但 uidvalidity 不同」；(2) 連伺服器查該 folder 當下的 `UIDVALIDITY`（STATUS 即可，不必 SELECT），跟檔內其他 folder 的世代號比對——**同一批號 ＝ 伺服器沒換世代、是狀態檔掉了；號碼變了 ＝ 真的換世代、舊 UID 不可比較**；(3) 只有第二種才非重抓不可。**不要反射性用 `--full-resync`**：它通常實作成 `clear_all()`，清掉**所有** folder 的 watermark，把「一個 folder 的問題」放大成整個信箱重抓；要放行單一 folder 用 `bes sync-imap --folder <name> --allow-bulk-fetch`（見上面「大量保護與 `--full-resync`」一節）。**也不要手寫 watermark 補成「DB 裡的最大 UID」**：看似精準，但會**永久跳過**該 UID 以下任何漏掉的信，而 UID 有缺號時你無法證明那個區間沒有漏（本例 3007 封散在 56794–59956，中間有缺號）——寧可多抓一次讓 dedup gate 吸收。順帶的認知修正：本地封數多於伺服器現有封數是正常的（本例 DB 3007 vs 伺服器 2061），長期歸檔庫本來就會保留伺服器上已被刪除／被 POP 收走的信，差額不是遺失。negative signal：一次性全量匯入（PST／mbox）沒有 watermark 概念；真的換了 UIDVALIDITY 世代時上面「不要重抓」的建議反過來。 `[jean-wan-mail-platform 2026-08]`

- **查詢時本機 CPU 飆高不一定是本專案**：曾經是本機防毒的即時掃描拖慢 DB 存取。診斷筆記只留本機，不進版控。

- **SMTP 收下 ≠ 最終送達 ≠ 出現在寄件備份**：收下之後仍可能退信；寄件備份只有在 APPEND 成功時才看得到。APPEND 警告不是重寄的理由（契約 #3）。
