# Capability D - Start a new thread

Use a new thread for a first contact, or for a topic that should stay out of every existing thread. When earlier correspondence on the topic exists, reply to it instead (`capability-c-reply.md`) so the history stays in one thread.

## 1. Write the body

Write plain UTF-8 text with no headers to `<current project root>/draft_<topic>.txt`. A Markdown pipe table becomes an HTML table; other Markdown stays plain text.

## 2. Draft

```bash
bes draft-new --to recipient@example.com --subject "Project Kickoff" --body-from <project root>/draft_<topic>.txt
bes draft-new --to a@example.com --to b@example.com --cc team@example.com --subject "Quarterly Update" --body-from <...>/draft.txt --attach proposal.pdf
```

The output ends with a recipient check that marks each address `seen`, `never seen (domain seen)` or `never seen`. The marks are warnings for Sean, not refusals.

## 3. Review and send

Follow `review-and-send.md`.
