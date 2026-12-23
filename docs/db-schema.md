# DB schema

欄位設計記憶；行數與最新 cutoff 用 SQL 查（`SELECT MAX(sent_at) FROM messages`），不記在這裡。

| Table | 重點 |
|---|---|
| `messages` | 核心 `subject` / `sender_*` / `sent_at` / `received_at` / `body_text`；thread `message_id` / `in_reply_to` / `references_header`；traceability `pst_source` / `folder_path` / `logical_locator`；discovery audit `source_input_mode` / `source_requested_from`；dedup `dedup_key` / `dedup_basis`；檢索 `recipient_search_text` / `attachment_search_text`；`thread_key`（indexed，connected-component 最小 `db_id`，`bes thread` 靠它單一等值查詢；**derivable cache**，`scripts/backfill_thread_key.py` 可重建；Message-ID 身分一律經 `query.normalize_message_id`：先去外側空白、再去角括號，大小寫不動，原始 header 不改寫；舊 cache 對 scratch DB 重跑 backfill 即修復，正式 DB 只有 Sean 親跑）；`thread_bridge_target`（inferred bridge 的 target **stable logical id**：`message_id` 或 `dedup_key`，不是 raw `messages.id`）／`thread_bridge_source`（只允許 `subject_heuristic` 或 NULL） |
| `message_recipients` | `recipient_type` ∈ {to, cc, bcc}, `email`, `display_name` |
| `message_references` | 每封信的 `In-Reply-To` 與 `References` 引用了哪些 Message-ID（`#224`），一封信對一個被引用的 ID 一列：`message_id`＝`messages.id`，`referenced_id`＝經 `query.normalize_message_id` 正規化的 ID（那封信可以不在庫裡），有索引。新增信件時靠它找同一對話串的信。**可重建的衍生資料**，完整性規則見下 |
| `message_references_pending` | 還沒登錄進 `message_references` 的信（`messages.id`），平常是空的 |
| `message_attachments` | 附件**檔名**索引；未做 OCR / 內文抽取 |
| `inline_image_messages` | 內嵌圖片記錄（`#187`），一信一列：有列＝「已記錄」（即使沒有任何引用），沒有列＝「沒有記錄」。`is_reply`＝帶 `In-Reply-To` 或 `References`；`boundary_found`＝現有的引用切除改動了 HTML 轉出的文字（不含圖片記號的文字；沒有任何 `cid:` 引用的信不做轉換，固定為 0，不代表「切不出界線」）。不是回信的信，每張圖的 `in_new` 都是 1，即使 `boundary_found` 為 1 |
| `inline_image_refs` | 每張被引用的相異圖片一列（`#187`）。`attachment_id`＝NULL 表示內文引用了圖、信裡沒有對應部分；`cid` 是解碼、去 `<>`、casefold 後的值；`in_new`＝落在新內容（同圖在新內容與引用都出現時取新內容那一處）；`ref_order`＝出現順序；`preceding_text`＝圖前最後一行文字（約 20 字，截斷以 `…` 開頭）；緊接另一張圖時改填 `follows_ref_order`；兩者皆 NULL＝位於開頭；`dot_collapsed`＝把連續的點收成一個才對上 |
| `imap_sync_progress` | IMAP 增量同步水位（per account/folder/uidvalidity 的 last UID），與信件同一個 commit、隨 DB 備份/還原；`.imap_watermarks.json` 只是鏡像 |
| `sync_state` | 同步執行紀錄，只有一列、每次同步蓋掉前一次：`started_at` / `ended_at` / `outcome`（`running`｜`completed`｜`failed`）。後兩欄不隨下一次開始而清掉（`#241`，可為 `NULL`，舊信庫由 `initialize_database` 補上，舊版 `bes` 不會寫）：**`last_success_ended_at`**＝上次成功結束時間，`NULL` ＝沒有成功紀錄；**`last_failure`**＝那次成功之後最近一次失敗，JSON `{ended_at, stage, message}`，成功時清成 `NULL`。`last_failure.ended_at` 與該列 `ended_at` 不同時，該列的失敗是舊版 `bes` 寫的，原因不明 |
| `message_fts` (FTS5) | 主旨 / 本文 / 收件人檢索欄 / 附件名 |
| `ingest_failures` | 解析失敗的 raw record，含 stage 標記供事後重 ingest。附件子失敗（`attachment-store` / `attachment-decode`）另帶 `attachment_name` / `attachment_size`（解析當下抽出的位元組數，供補回時核對），並用 **`resolved_at`** 表示「已解決」：`NULL` ＝ 仍開著（每次 `sync-imap` 開頭會用還在本機的原始信重試）；有時間戳 ＝ 已解決，有三種來源：(1) 已用原始信補回（`#255`）；(2) **已放棄**（`#256`）＝人工下 `bes db abandon-attachment-failure`：同一列 `resolved_at` 設為放棄當下、`abandon_reason` 記理由（「已放棄」就是 `abandon_reason IS NOT NULL`，系統從不自己寫 `abandon_reason`）；(3) **自癒（Self-healed，`#31`）**：訊息層級失敗（`error_stage` 非 `attachment-*`）其相同來源與位置（`pst_source`、`logical_locator` 及 `folder_path`）之訊息已在失敗記錄之後成功入庫，由 IMAP sync 等路徑的 sweep 自動設定 `resolved_at` 為當前時間戳（`abandon_reason` 保持 NULL；自癒非放棄）。`resolved_at` 有值讓所有既有的 `resolved_at IS NULL` 過濾自動略過它（不重試、不計數）。舊資料庫在 `initialize_database` 時原地補欄位，舊列的 `attachment_name` / `attachment_size` / `resolved_at` / `abandon_reason` 皆 `NULL`（沒有 `attachment_name` 的舊列不重試，但仍算未解決、可被放棄） |

**`messages(pst_source, logical_locator)` 索引（`idx_messages_source_locator`）**：依「來源＋位置」找信用的，不是 UNIQUE（重用 UID 的舊資料可能有兩封信在同一位置，`#17`）。為兩個查找而加：`storage.stored_dedup_keys_at_locator`（重走已存在的信時的附件回填，每封一次；同步開頭的附件重試也用）與 `storage.close_self_healed_failures`（失敗自癒，每次同步或 maildir 匯入結尾一次）；少了它，前者每封掃一次整張 `messages`，後者每筆未結的訊息層級失敗掃一次。其他以 `pst_source` 篩選的查詢也可能用到，要改或拿掉前先搜尋 `pst_source`。新建的信庫與既有信庫都由 `initialize_database` 補上，不需要回補腳本；不呼叫它的指令（唯讀指令、寄信、`bes db reindex-fts`）不會補。

**`message_references` 必須完整才能查**（`#224`）：漏登一封舊信，新信就會接到錯的對話串，而且不會報錯。

- **誰沒登錄由信庫自己記**：`messages` 上的三個 trigger（`trg_message_references_insert` / `_update` / `_delete`）在信件新增、`in_reply_to` 或 `references_header` 改變時把信列入 `message_references_pending`，刪除時清掉它的列（`INSERT OR REPLACE` 不觸發刪除 trigger；舊列在同一個 `id` 再次登錄時才清掉，換了 `id` 就留著，但查不到信，沒有影響）。trigger 存在信庫檔案裡、只用內建 SQL，所以還沒更新的舊版 `bes` 寫入時也會列入。
- **先補齊再查**：`message_references.register_pending_references` 在每次對話串歸屬之前，於同一個交易裡把清單上的信（含剛新增的這封）登錄完，最後才清空清單。整組都不存在、或少了任一 trigger 或 `message_references` 時整組重建，並把所有舊信列入；升級後第一次新增信件會因此多花幾秒，期間佔住寫入鎖。那封信寫入失敗時，`persist_message` 會把這次建表與登錄連同信件一起還原（`#234`），下一封再做一次。只有 `message_references_pending` 被刪時，trigger 會先讓新增信件報錯，輪不到重建：刪掉三個 trigger，下一次新增信件就會整組重建。它不改信件，也不重算既有的 `thread_key`。
- **唯讀路徑不用這張表**，也不會建立它；`initialize_database` 同樣不建，要到第一次新增信件。
- **強制重建**：執行 `DROP TRIGGER trg_message_references_insert`，下一次新增信件就會整組重建。改了 `thread_key.referenced_message_ids`、`_tokenize_references` 或 `normalize_message_id` 的結果之後必須這樣做，舊的列才會跟上（`thread_key` 也要另外 backfill）。
- **整組移除**：先刪三個 trigger，再刪兩張表。順序反過來，trigger 會因為找不到表而讓信件的新增或刪除失敗。

**`inline_image_*` 兩張表無法只從信庫重建**（`#187`）：信庫不存 HTML 與原信。只有整封 `.eml` / maildir 匯入（IMAP 同步、`bes import --maildir`）在信件首次入庫時記錄；PST 匯入、寄出的信、升級前的舊信、重複匯入都不記錄。記錄過程出錯時信件照常入庫、沒有任何列，`ingest_failures` 多一列 `error_stage='attachment-inline-record'`（不重試、不自癒，也不能用 `bes db abandon-attachment-failure` 放棄，`bes db doctor` 不列出），並在 stderr 印一行不含信件內容的警告。

**thread-bridge 只寫 `thread_bridge_*` 兩欄，真實 header 保持原樣**：`scripts/bridge_orphan_outbound.py` dry-run 先列 evidence，confirmed mode 才寫並重算 `thread_key`；清掉兩欄重跑 `backfill_thread_key.py` 即回到 header-only assignment。
