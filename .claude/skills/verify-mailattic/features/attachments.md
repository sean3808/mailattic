# 附件

列出一封信的附件，並複製到指定資料夾。

## Sub-features

- `attachments-list`：列出名稱、大小與雜湊。
- `attachments-export`：匯出的檔和信裡的附件逐位元組相同。

## How to get to it (user POV)

- `bes attachments --message <id> --copy-to <資料夾>`
- MCP 的 `mail_attachments`、`mail_attachment_export`

## Driving it with verify_real_mail.py

Preconditions: 樣本裡至少一封信有附件。

- **匯出**：`exported attachment bytes`。讀落地的檔，不看指令自己報的數字。

## Gotchas

- 同一封信夾兩份一樣的檔，內容只比一次。
- 轉寄信是整封當一個附件，裡面的檔不另外列。
