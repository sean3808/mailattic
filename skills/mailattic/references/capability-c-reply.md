# Capability C - Reply to a stored mail

A reply needs the original's RFC822 `message_id`. Without it, find the mail first (`capability-b-find.md`): `bes search ... --json` returns it in each hit's `message_id` field (`null` when the mail has none), e.g. `<abc123@example.com>`. Pass that string verbatim; the integer `id` is not an anchor.

You write the body; `bes` assembles headers, quotes the original, and sends only what Sean reviewed.

## 1. Write the body

Write plain UTF-8 text with no headers to `<current project root>/reply_<topic>.txt`. A Markdown pipe table (header row, `---` row, rows of equal cell count) becomes an HTML table; other Markdown stays plain text.

## 2. Draft

**Choose the anchor.** Anchor on an inbound mail of the same thread. A sent row that came from archive-scrape can list only the recipients of one delivery batch, so its To/Cc may miss whole domains and a reply-all from it drops them silently; `draft-reply` refuses such an anchor. Only when no inbound mail exists and you have verified the recipients by hand, pass `--allow-archive-anchor`, and give the approved list with `--replace-recipients --to ...`.

**Choose the recipients.** The default is reply-all on the original without ourselves. Then:

- `--to` / `--cc` / `--bcc` add addresses; an explicit placement overrides where the derivation put them.
- `--exclude` removes derived addresses only.
- `--replace-recipients` ignores the derivation and uses only the explicit list.

Each explicit address is a single, syntactically complete address with an ASCII addr-spec; malformed raw syntax or a non-ASCII addr-spec is refused with exit 2 before env / DB I/O and no draft, while a Unicode display name such as `"王小明" <audit@example.com>` is fine. Contradictory or invalid recipient flags stop the command before anything is read or written, and the message names the fix: apply it and rerun.

**Choose the subject.** It defaults to `Re: ` plus the original subject. When the anchor's subject does not describe this mail (asking the same contact for something new on an old thread), give `--subject "<text>"`: used as given, thread unchanged.

```bash
bes draft-reply <rfc822_message_id> --body-from <project root>/reply_<topic>.txt
bes draft-reply <rfc822_message_id> --body-from <...>/reply.txt --attach quote.pdf --cc sales@example.com
bes draft-reply <rfc822_message_id> --body-from <...>/reply.txt --replace-recipients --to approved@example.com --subject "索取文件（範例）"
bes draft-reply <archive_rfc822_message_id> --body-from <...>/reply.txt --allow-archive-anchor --replace-recipients --to approved@example.com
```

`--env-file` is needed only to send from another account.

`draft-reply` fetches the original from the mail server to quote its HTML, and each server step can take up to 30 seconds: give the command a shell timeout of at least 10 minutes, or run it in the background. If it is cut off or you are unsure whether it finished, run `bes list-drafts` before anything else; a blind rerun makes a second draft.

On success it prints the draft id, `From:`, subject, the final `To:` / `Cc:` / `Bcc:`, attachments, `fingerprint:`, `Quote:` and the recipient check. Compare To/Cc/Bcc with the list Sean approved; the anchor mail alone does not tell you who receives this one.

## 3. Review and send

Follow `review-and-send.md`. A sent reply is stored with `pst_source` `outbound-bes`, so a later find sees it.
