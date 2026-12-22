# Capability A - Sync

`bes sync-imap` pulls the inbox and the server's sent folder (`寄件備份`), so mail Sean sent from Outlook arrives the same way as mail he received. Mail sent outside Outlook never reaches that folder.

## When to sync

Sync before a find whose target may be new: today, the last day or two, a mail that just arrived, or a mail Sean just sent. A lookup of older mail needs no sync. To answer "how fresh is the archive", the sync call below is the check: its skip line reports the last sync time and whether it failed.

```bash
bes sync-imap --pre-task --json
```

`--pre-task` is safe to call every time: within 15 minutes of the previous attempt it skips. An attempt is not a success: a failed run also starts the 15 minutes, and its skip result says so (`last_sync_failed: true`). Read the result:

- `synced` with exit 0, or `skipped` with `last_sync_failed: false`: go on; the archive reflects the last successful sync time, not mail that arrived afterwards.
- `last_sync_failure_stage: in_progress` (the other sync calls print `another sync is running`, exit 0): nothing was synced by this call. Do not retry and do not start a competing sync; answer from the existing data and say it may not be current.
- Any other `last_sync_failed: true`, a non-zero exit, or `status: failed`: the archive may be incomplete. Tell Sean, and keep that caveat on every answer that depends on recent mail. A retry inside the 15 minutes only repeats the skip.

To see how much a sync would fetch without writing anything: `bes sync-imap --dry-run`.

## Failures

- **`another sync is running`**: not a failure and not something to get around. Only one writing sync runs per archive; the second one skips (`--full-resync` is refused with a non-zero exit). Do not retry or race it, and do not end its process: answer from the existing data and say it may not be current.

- **`bulk_guard ... exceeds bulk threshold 500`**: a guard, not a breakage; a folder would be fetched from the start. The other folders sync normally and the run exits 1.
  - Report the folder and count to Sean **before** running the command the message gives: `bes sync-imap --folder <name> --allow-bulk-fetch`. It releases that folder only.
  - `bes sync-imap --full-resync` is not the way out: it re-walks the whole mailbox, which takes hours at this data size, and falls under rule 4 in `SKILL.md`.
  - `--full-resync --folder <name>` still clears **every** folder's progress; an interrupted one leaves the other folders to start over.
- **IMAP timeout or connection reset (exit 1)**: retry `--pre-task` once, after the 15 minutes have passed.
- **A message that cannot be stored (exit 1, names a UID)**: sync stops at that UID on purpose so no mail is lost silently, and retries it next time. When the same UID blocks every run, report it to Sean.
- **`skipped folder: LIST returned a folder name that is not ASCII`**: only that folder was skipped; report the folder name to Sean.
- **`new=0 deduped=0`**: no new mail; not a failure.
- **No sync log for today** (no `mbsync-<date>.log` for today in mailattic's sync log directory): the daily schedule did not fire. Ask Sean to check Task Scheduler.
- **Attachments that failed to store** (`still failing` > 0 on the `attachment-retry:` line, or `unresolved_attachment_failures` > 0 in `bes db doctor`): every sync retries them. Giving one up (`bes db abandon-attachment-failure`) is Sean's decision.

Beyond that one retry, report the failure and let Sean decide on further retries.
