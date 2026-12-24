---
name: mailattic
description: >
  Sean's mail archive (years of mail plus a daily IMAP sync) through the global `bes` CLI, from any project.
  Use to find old mail, a past quote or commitment (查歷史信件、報價、承諾), check whether a mail arrived (今天有沒有收到), summarise years of correspondence with a contact (歷年往來), export attachments or an original, sync the mailbox (同步), reply to a stored mail (擬回覆), or draft a new mail (起新信).
---

# mailattic

`bes` reads and writes Sean's mail archive (SQLite + full-text index, years of mail). `bes <command> --help` is the authority on every flag and argument; read it before using a flag you have not used in this session. This skill carries what `--help` cannot: which path to take, how to read results that are wrong without saying so, and what must never happen.

## Calling bes

Run the released global `bes` from the current project; the database resolves from `--database`, then `MAILATTIC_DB`, then the config's `database` key:

- Use the `bes` in `uv tool dir --bin`. When the current project has its own `.venv` with a `bes` in it, call the global one by absolute path.
- Call `bes` directly, with the current project as the working directory, never with `uv run bes` or from inside the mailattic repo: both bind the call to the mailattic development environment, which breaks independently of the released tool.
- Drop an inherited `VIRTUAL_ENV` before the call.

When Sean wants an evaluation or trial run that only reads the archive, set `MAILATTIC_READONLY=1` in that run's environment: `bes` then runs query commands and refuses everything else (sync, drafts, sends, `export-original`, all of `bes db`, and `bes attachments --copy-to` into the attachment store or a drafts folder) with exit 2. If a call of yours is refused because of this variable, leave the variable set, skip that step and report it. It covers only `bes`, not the Python API, the MCP server or scripts that open the database themselves.

Writing a program that calls `bes` → read `references/calling-from-code.md`.

Bundled scripts run as `uv run {SKILL_DIR}/scripts/<name>.py`, where `{SKILL_DIR}` is the base directory shown when this skill loads.

Two identifiers: the integer `id` (db_id) addresses a mail in `bes show` / `bes thread`, and changes after a rebuild; the RFC822 `message_id` string is the stable reference and the only anchor `bes draft-reply` accepts.

## Rules for every capability

1. **Zero hits:** Change the query (widen dates, check keyword syntax, or try synonyms) and search once more without syncing. If still empty, report "no matching mail in the archive (synced through <time>)" using the search stderr line. If it says the last sync failed, did not complete, or its status is unknown, or no successful sync is recorded, say it cannot be confirmed because the archive may be incomplete. If a zero-hit `bes search` has no such stderr line, say the archive's freshness cannot be confirmed. Sync again only when Sean asks.
2. **Sean approves every send.** Present the draft as `references/review-and-send.md` describes, wait until Sean says to send, then send with `--fingerprint`.
3. **A mail that went out stays sent.** After a partial send, an SMTP close warning, a record warning, an append warning, or a draft stuck in `sending`, follow `references/review-and-send.md`; the mail is never resent whole.
4. **Sean decides irreversible maintenance.** `bes db abandon-attachment-failure` runs only after Sean says so; leave `--yes` to him. `bes sync-imap --full-resync` needs no approval: run it only when the sync progress itself has to be rebuilt, answer its confirmation prompt yourself, then report the reason, the duration and the result. A bulk-guarded folder needs no full resync: report its message count to Sean, then release that folder alone with `bes sync-imap --folder <name> --allow-bulk-fetch`.
5. **Files you write go in the current project root** (reply bodies, saved originals); the mailattic repo stays read-only. Point to a mail by `message_id` instead of copying it into memory.

## Routing

Read the reference for the task before acting:

| Task | Read |
|---|---|
| Sync, or check how fresh the archive is | `references/capability-a-sync.md` |
| Find mail, quotes, commitments, unanswered mail, attachments, originals, contact history | `references/capability-b-find.md`; add the sync reference when the target may be new: today, the last day or two, a mail that just arrived, or a mail Sean just sent |
| Reply to a stored mail | `references/capability-c-reply.md` and `references/review-and-send.md` |
| Start a new thread | `references/capability-d-new-thread.md` and `references/review-and-send.md` |

A reply needs the original's `message_id`; without it, find the mail first. A reply stays the default whenever earlier correspondence on the topic exists.

## Not available

- Semantic or vector search: keyword search only.
- Attachment content (OCR, text inside files): only attachment names are indexed.
- Editing a saved draft: delete it and generate a new one.
- Sending every pending draft at once: `send-batch` takes an explicit list.
- An HTTP or MCP route for this agent: the CLI is the interface.
- `bes scrape-archive` as a routine step: it is a manual fallback Sean runs himself; `bes sync-imap` already brings in sent mail.

## Reporting problems

When `bes` or this skill misbehaves, disagrees with itself, or lacks a capability, open an issue with the command, the key output, and expected versus actual behaviour: `gh issue create --repo sean3808/mailattic`. Use placeholder addresses and subjects in the issue; the repository is public.
