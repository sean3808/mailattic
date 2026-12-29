# 功能對照

| 功能 | 說明 | 自動檢查 |
|---|---|---|
| [匯入與欄位](import.md) | 信件檔變成信庫裡的一列 | 有 |
| [查詢](search.md) | 關鍵字、寄件人、日期、對話串 | 有 |
| [附件](attachments.md) | 列出與匯出 | 有 |
| [草稿與寄送把關](drafts.md) | 新信、回信、未呈審不寄出 | 有，不含真的寄出 |
| [MCP](mcp.md) | CoWork 看到的工具 | 有，不含回應過長時的縮減 |

## 沒有涵蓋

| 沒涵蓋 | 改到時怎麼做 |
|---|---|
| `bes sync-imap` 連真的伺服器 | 跑 `tests/test_imap_*` 的相關檔；合併後看下一次排程同步的 log 是不是 `exit=0` |
| 真的寄出與寄件備份 | 跑 `tests/test_outbound_send.py`、`tests/test_imap_append.py`。要實際寄信先問 Sean |
| 從 PST 匯入、匯出原信（`.msg`） | 要開著的 Outlook，照 `docs/rebuild-db-from-pst.md` |
| 正式信庫的資料量與速度 | 用唯讀查詢比較改動前後的時間 |
