# 草稿與寄送把關

寫新信或回信會先存成草稿。沒有對上指紋，就不會寄出，也不留寄送紀錄。

## Sub-features

- `draft-new`、`draft-reply`：檔案裡的收件人、內文、附件與指紋，和指令說的一樣；回信接在原信後面。
- `send-refused`：沒給指紋或指紋不對，都拒絕。

## How to get to it (user POV)

- `bes draft-new --to … --subject … --body-from <檔>`
- `bes draft-reply <Message-ID> --body-from <檔>`
- `bes send-draft <draft_id> --fingerprint <sha256>`

## Driving it with verify_real_mail.py

Preconditions: 無。

- **草稿**：`draft-new says what it wrote`、`draft-reply says what it wrote`。
- **把關**：`unreviewed send is refused`，並確認 `outbound/markers` 是空的。

## Gotchas

- 草稿會自動把自己放進 Bcc，那是設計。
- 回信引用原信要連伺服器；這裡連不上，會改用信庫存的文字。那條路正常時的樣子由 `tests/test_reply_quote_original.py` 管。
- 行為契約 #2、#3、#7 管這一塊，改之前先讀 `docs/behaviour-contracts.md`。
