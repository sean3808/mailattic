# Review and send (replies and new threads)

`bes` checks only that what is sent equals what was reviewed (the fingerprint). Whether Sean actually saw the draft is your duty, and no tool catches a skipped review.

## Present the draft

Read the draft back from its final `.eml`, not from the body file you wrote: `draft-reply` appends the quoted original, so the file is not what recipients get.

```bash
bes show-draft <draft_id>
```

(It locates the draft using `--database <path>`, then `MAILATTIC_DB`, then `database` in `%APPDATA%\mailattic\config.toml` or `MAILATTIC_CONFIG`.)

Show Sean, in one message, then stop and wait:

- the draft id and the fingerprint, labelled
- the sending account (`From:`)
- the subject
- To, Cc and Bcc in full, never summarised as "the customer and 3 others"
- every recipient that `draft-new` / `draft-reply` marked `never seen` or `never seen (domain seen)`, named one by one: these are where typos and unvetted addresses hide
- the body as the recipient will see it, including the quoted original; when the quote carries prices, quantities or other parties' details, list them
- attachments with sizes, or "none"
- for a reply, the quote source (below)

**Quote source** (`Quote:` line from `draft-reply`):

- `Quote: original message (cleaned)`: the HTML part quotes the customer's own HTML with scripts, forms, comments, background images and some layout styles removed, so it can look slightly different from what they sent. Review it from the HTML section of `bes show-draft <draft_id>`; the plain-text part carries only the stored text.
- `Quote: stored text (<reason>)`: both parts quote the stored text. Give the reason, and give the `Quote notice:` sentence whole on its own line: translate it if Sean reads another language, but keep all of it and add no explanation of your own. Whether to regenerate is Sean's call.

**Several drafts**: one summary table (draft id, From, subject, full To/Cc/Bcc, attachments, quote source), one authorisation for the table. Under the table, give each `stored text` draft's reason and whole `Quote notice:` on their own lines. Show a shared template body once plus each mail's varying fields; show differing bodies in full.

Send only after Sean says to send ("寄", "送出", "幫我寄"). To change a draft: delete its `.eml`, regenerate, and present the new draft id and fingerprint again. Old drafts are not retired automatically, so send only the draft id and fingerprint from the latest review.

## Send

```bash
bes send-draft <draft_id> --fingerprint <sha256>
bes send-batch <id1>=<sha1> <id2>=<sha2>
```

Always pass the fingerprint. Your shell tools, background tasks and Claude Code's `!` are not terminals, so a send without one is refused there; the only path without a fingerprint is a terminal Sean opens himself. The private send helpers (`_prepare_draft_for_send`, `_submit_prepared_draft`) are not an interface.

- **Fingerprint mismatch**: the draft changed after review, or the id and fingerprint are from different drafts. Go back to presenting the current draft; never compute a fingerprint yourself. In a batch only that draft is refused and the rest are sent: read the per-draft report and redo only the `failed` ones.
- **Batch pacing**: `send-batch` waits 90 seconds between drafts so the server does not start refusing recipients; let it run. When the wait is interrupted, run `bes list-drafts` and continue with the drafts not yet sent, listed explicitly; a draft marked `sending` follows the procedure below, and you never resend blindly.
- **`From:` is not the expected account**: stop before sending, tell Sean, and regenerate with `--env-file` pointing at the right account's settings.
- **Settings file missing, a `MAIL_FONT_*` value rejected, or SMTP authentication failing**: tell Sean which one; the settings file is his to edit.

## After the send: a mail that went out stays sent

| Signal | Meaning | Do |
|---|---|---|
| `Partially sent` (exit 3), batch outcome `partial` | Sent; SMTP refused the listed recipients | New draft to the `refused` addresses only |
| `SMTP close failed after accept`, `close_warning` | Sent; only closing the connection failed | Nothing more to send |
| `Record warning:` on stderr, `record_warning` field | Sent; the local archive record failed | Do not resend; later sync can import it if either the Sent-folder copy or the Bcc-to-self copy arrived |
| Append warning on stderr | Sent; Outlook's sent folder may not show it | Confirm through the archive (`pst_source` `outbound-bes`) or the Bcc-to-self copy |
| `status: sending` in `list-drafts`; `send-draft` refuses it, `send-batch` skips it | An earlier send did not finish and may have gone out | The procedure below |

`sent` means the submission server accepted the mail; it can still bounce.

**Draft stuck in `sending`**: some or all recipients may have the mail, and a send may still be running. The message and `bes list-drafts --json` give the marker file path. Resend only when Sean is certain no send is running and no recipient received it: then delete the marker file and resend through review and fingerprint again. When anyone received it, or nobody can be sure, keep the marker and leave it. One exception: a message saying `SMTP login was rejected ... the mail was not sent` means nothing went out; after the credentials are fixed, delete the marker and resend.
