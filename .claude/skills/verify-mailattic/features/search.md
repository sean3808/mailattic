# 查詢

用關鍵字、人、日期或對話串找信。最怕的是少給結果又沒有警告。

## Sub-features

- `search-day`：整個台北日，頭尾都含。
- `search-sender`、`search-keyword`：該有的都要在。
- `search-empty`：沒有結果時，stderr 要說明資料新到什麼時候。
- `thread`：回信和它回的那封在同一串。

## How to get to it (user POV)

- `bes search --from-date <日> --to-date <日>`、`--sender`、`--keyword '"代號"'`
- `bes thread <Message-ID>`

## Driving it with verify_real_mail.py

Preconditions: 樣本裡有回信，主旨裡有英數代號。

- **條件**：`search by day`、`search by sender`、`search by keyword`。
- **零筆**：`no hits says how fresh the archive is`。
- **對話串**：`thread holds a reply and its parent`。

## Gotchas

- 關鍵字只查「主旨裡有的都要找到」；內文命中的多出來是正常的。
- 帶標點的代號要用雙引號包住，否則會拆成幾個字分別比對。
