# 匯入與欄位

把 maildir 裡的信件檔讀進信庫。時間、寄件人、主旨、收件人與附件內容要和原檔一致。

## Sub-features

- `import-count`：每個檔不是匯入就是判定重複，沒有失敗。
- `import-fields`：寄件時間、寄件人、主旨、To／Cc。
- `import-files`：附件內容逐位元組相同。

## How to get to it (user POV)

- `bes import --maildir <帳號資料夾> --account-email <地址>`
- 每日的 `bes sync-imap`（同一套解析與寫入）

## Driving it with verify_real_mail.py

Preconditions: `maildir_root` 有最近的信。

- **匯入**：`import accounts for every file`、`import has no failures`、`every message is stored`。
- **欄位**：`sent time`、`sender`、`subject`、`recipients`。
- **附件**：`attachment bytes`。

## Gotchas

- 標準函式庫自己讀不出地址或主旨的信不下判斷，所以 `compared` 會比總數少一點。
- 沒有 `Message-ID` 的信只算進總數，不比對欄位。
