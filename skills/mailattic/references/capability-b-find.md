# Capability B - Find

Turn what Sean remembers into specific mails, then answer the business question (a quote, a commitment, whether we still owe a reply) with the evidence attached.

`{SKILL_DIR}` below is the base directory shown when this skill loads.

## Finish the find, then report

Run the find to the end on your own: search, swap keywords, widen dates, cross-filter and read mails, then report once.

- **Verify before naming a mail from Sean's clues.** Read its body and check it against every clue Sean gave (counterparty, topic, time, numbers). State any clue that does not match.
- **Evidence.** Each mail named from his clues carries subject, sender, date, `message_id` and the matching snippet. `search --json`, the cross-filter and `show --format text` leave `message_id` out: take it from `bes show <db_id> --format json`, `bes thread` or `search --full-body --json`. A listing or contact history needs only subject, sender and date, plus `message_id` for a mail you cite.
- **Ask only in three cases while searching:** several mails fit every clue equally well (a tie); there is no searchable word; or a search returns over 200 hits, the clues Sean gave are used up and it still cannot be narrowed.
- **A tie is Sean's to break.** List each tied mail with that evidence and what differs between them, and end the reply by asking which one. The newest wins only when Sean asked for the latest.

The find ends with the report. When Sean's request already asked for a reply, go on to `capability-c-reply.md`.

## Choose the path

Pick the first that fits:

1. **Freshness first.** When the target may be new (today, the last day or two, a mail that just arrived, or a mail Sean just sent), run the sync check in `capability-a-sync.md` before searching.
2. **Strong anchor**: a product, part or order code plus the counterparty's domain. One search converges:
   ```bash
   bes search --participants-domain supplier.example --keyword '"PRODUCT-A"' --limit 50 --json
   bes thread <db_id> --format text
   ```
   One thread → read it and extract by hand. Hits spread over several customers' domains → go to the five stages (Stage 3.5 splits them).
3. **Listing, no memory to resolve** ("today's mail", "last week's mail from a domain"): one `bes search` with dates or a domain, no keyword; list the results.
4. **The whole relationship** ("how long have we corresponded", "who there writes to me"): `bes contact-history --contact <email>` or `--domain <domain>`, `--format json`. Mails with no sender count in `unknown_count`, outside both the inbound and outbound counts. Then narrow to a period or person and drill down with the five stages if a specific mail is needed.
5. **The anchor is a file** ("that PDF", a file name, a language version): `bes attachments`, see "Attachments" below.
6. **A vague memory**: the five stages.

## Reading search results

These are the places where a result looks complete and is not:

- **Truncation.** `bes search` returns at most 20 rows by default. Read stderr for the truncation line; if present, narrow by date or sender domain, or raise `--limit` and search again. For "list everything since X", raise `--limit` until the truncation line disappears, then report the time window and the total.
- **Keyword syntax.** Read `bes search --help` before writing a `--keyword` with operators, phrases, or a code containing punctuation: a lowercase operator or an unquoted `PEN-100` silently searches for something else.
- **Order.** With `--keyword`, rows come by relevance, which lifts the short original above the long reply chain quoting it. For the newest mail, search without a keyword or sort by `sent_at`.
- **Where the hit is.** `match_in: new` means the shown snippet's hit is in this mail's own text, `quoted` means quoted history: to find the original source of a quote, keep the `new` ones. `match_field: null` means the terms matched recipients or attachment names, not text you can read. The snippet is centred on the hit and is usable as evidence.
- **Direction.** `direction` (`inbound` / `outbound` / `null`) comes from the addresses declared as Sean's own (`bes identity`), so a colleague on the same domain is `inbound`. Use the field; comparing domains yourself misjudges colleagues. When every mail reads as inbound, run `bes identity list`: an empty set makes everything inbound without an error.
- **Bodies.** Read a mail with `bes show <db_id> --format text` (HTML cleaned); a whole conversation with `bes thread <db_id> --format text`; add `--new-only` on long threads to drop quoted history. For many mails at once, `bes search ... --full-body --json` returns each cleaned body, `message_id` and thread fields in one call.
- **Stable references.** Cite a mail by `message_id` (or `dedup_key`); the integer `id` changes after a rebuild.

## Five stages

### Stage 1: Terms

Split Sean's wording into MUST terms (customer, person, order or product code; usually one or two), CONTEXT terms (the topic: lead time, spec, price, quote; three to five, any may match), and a time range if he gave one. Search with whatever he gave, even one generic word or a bare customer name; ask him back only when there is no searchable word at all.

### Stage 2: Coarse search

```bash
bes search --keyword "<MUST term>" --from-date 2025-04-01 --to-date 2025-07-01 --limit 50 --json > .tmp_search.json
```

Add domain or sender filters when Sean named the other side. When the hits are dozens of mails of one repeating order thread, move to Stage 3 rather than tuning the keyword.

### Stage 3: Cross-filter

For "MUST and a CONTEXT term in the same mail":

```bash
uv run {SKILL_DIR}/scripts/find-cross-filter.py --must "範例客戶" --context "交期,規格,價格,報價,單價,數量" --from-date 2025-04-01 --to-date 2025-06-30
```

(The context words are the Chinese the mails are written in: lead time, spec, price, quote, unit price, quantity.) Each hit prints a snippet around the matched word. Narrow to under 20 candidates, then read them. When the snippet misses the key sentence, the mail may use English for it: add English synonyms to `--context`. For the conversation around one hit, `bes thread <db_id> --format text`.

### Stage 3.5: Split by customer, extract prices

Run it when hits span several customer domains, or the question is about a quote, price or commitment (even for one customer). Rerun the cross-filter once per domain:

```bash
uv run {SKILL_DIR}/scripts/find-cross-filter.py --must "範例客戶" --context "交期,規格,價格,報價,單價,數量" --from-date 2025-04-01 --to-date 2025-06-30 --participants-domain customer-a.example
```

`--participants-domain` matches the exact domain of the sender or any recipient (no subdomains, no look-alikes). Then read each group's thread and extract prices by hand:

- A bare "we quote 250" without unit or currency is a quote; invoice numbers and numbers inside specs are not.
- Attach the snippet and its db_id to every extracted value.
- A doubled dot in a copied value (`example..com`, `1..5`) is usually a mail-server artefact: report the value with one dot and say the body shows two.
- In a body table, `item |  | 5` keeps one slot per column, blanks included; read values by position against the header row.
- A line starting with `[表格失真提示]` (table fidelity warning) means the columns of the table below it, or of every table in the mail when it is the first line, could not be recovered. A table broken into one cell per line with no warning is the same case in older mail. Assign no value to a column from that text: report the mail and offer the original (`bes export-original`).

Keep each customer's mails and values in its own group. When Sean named no customer, report every group with its evidence; when he named one, the others go under "Excluded candidates".

### Stage 4: Read, check whose turn it is, report

Read each candidate mail or thread with `bes show` / `bes thread --format text`. Then, for the confirmed mail or each tied candidate, check whether we owe a reply:

```bash
uv run {SKILL_DIR}/scripts/ball-in-court.py --seed-db-id 123
uv run {SKILL_DIR}/scripts/ball-in-court.py --seed-db-id 123 --no-thread
```

It looks at the chronologically last mail: inbound with a question or chasing word means `[BALL-IN-COURT]`. `[indeterminate]` (exit 3: the thread hit the 100-mail cap, or a date is missing) and `[unknown-direction]` both mean "cannot tell", never "nothing unanswered". Polite phrases trigger it too, so present it for Sean to judge.

The report has five sections:

```
## Facts
db_id / message_id / subject / From / To / CC / sent_at / source / folder
The cleaned body in full for the confirmed mail or each tied candidate (any other candidate gets its evidence line only); for several mails, in time order, marking the final version.

## Prices / commitments
Each value with its snippet and db_id. Asked about price but found none: "the archive has no explicit quote from this customer for this product".

## Ball-in-court
The mail the other side is waiting on, with its db_id; or "no unanswered inbound"; or "cannot determine" with the reason.

## Excluded candidates
Every customer or thread looked at and excluded, with the reason (e.g. "excluded 乙商行, msg 123-124: same product, different case").

## Caveats
Hand-extracted values (currency-less wording is easy to miss); single-dot corrections; table values not assigned to columns; archive cutoff = newest sent_at.
```

## Zero hits

Apply rule 1 in `SKILL.md`. When `find-cross-filter.py` returns zero, the search once more step is `bes search --keyword <MUST>` with widened dates: if that also returns zero, read its stderr line; if it returns rows, treat them as candidates and continue as usual. A zero-row listing is not re-queried; report it with the time from its stderr line, applying rule 1's uncertainty caveats. Contact-history results are answers as they stand.

More than 200 hits usually means the MUST term is too generic: narrow it yourself with dates, a domain or a second term, and ask Sean for a customer or code once the clues he gave are used up and it still cannot be narrowed.

## Attachments

```bash
bes attachments --name-contains TAG --participants-domain customer-a.example --ext pdf --from-date 2025-04-01 --to-date 2025-04-30 --json
bes attachments --name-contains TAG --participants-domain customer-a.example --ext pdf --copy-to <dir>
```

One row per attachment. Cite the source mail by `rfc_message_id` or `dedup_key`. When exporting:

- Only `failed` makes the export exit non-zero. Read the per-row outcome: `skipped-non-exportable` rows (attachments known by name only, common in scraped mail) and `skipped-existing` rows were not copied.
- `exportable=false` means no stored payload; `exportable=true` can still fail when the stored file is missing or damaged.
- A mail forwarded as an attachment is one `.eml` row; its text is not searchable through the outer mail. Export it and read the `.eml`.
**An inline image** means what the text beside it says; size tells nothing (logos and quoted images sit in the same list). For "the image in that mail": `bes show <db_id> --format text --new-only` lists the new content's images after the body, each with the text before it; `bes attachments --message <db_id> --new-inline-images --copy-to <dir>` exports them; view the files. Reading the result:

- "重複出現" is a likely signature image and is not exported. If Sean expects a picture that was skipped, export it by name (`--name-contains`).
- "分不出新舊界線": some listed images may be quoted history; judge each by its sentence and tell Sean it is uncertain.
- "沒有內嵌圖片資訊" (PST mail, mail stored before this was recorded) is not "no images": match the body's `[cid:<name>@<suffix>]` markers to `attachment_name` and export with `bes attachments --message <db_id> --name-contains <name> --copy-to <dir>` (Outlook reuses `image001` across mails, so `--message` is what isolates it). No marker, or none that matches: show Sean the attachment list.

## Originals and headers

`bes export-original <db_id> --copy-to <dir>` retrieves the original from its source (`.msg` through Outlook for PST mail, `.eml` from the mail server for synced and sent mail), for checking tables or layout in Outlook. Read the status before telling Sean anything:

- `not_found`: the source was searched completely and the mail is not there.
- `failed`: the tool could not be sure (part of the source unreadable, several copies found, Outlook not running, the PST not open in Outlook, the mail server unreachable or refusing the login, a scraped mail with no original). Relay it as "could not be retrieved automatically; find it in Outlook by subject, sender and date", never as "the mail does not exist".

`bes show <db_id> --headers` prints the original header section (route, source IP, SPF/DKIM) for mail synced since headers were kept; older mail says no header data is available. Headers name internal hosts and addresses: quote only the lines the question needs.

## Wrap-up

Delete the temp files (`rm .tmp_*.json`). When Sean will keep citing a mail, save it as `originals_<topic>_<keyword>.txt` in the current project root and give him the path.
