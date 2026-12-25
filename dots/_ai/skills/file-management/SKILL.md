---
name: file-management
description: Browse, inspect, classify and reorganize local files with Skwir, Yazi, and shell queries; use for inbox triage, media collections, and reviewed bulk operations.
---

# File management

Skwir is the graphical query-oriented file manager. On desktop hosts, use its
registered MCP server when the operator has a Skwir window open. Its commands
include entries, query.search, query.describe, ui.sort, shelf.add, tags.edit,
and rename_bulk.preview. Use the exposed schemas, not guessed arguments.

- Query and inspect first. Prefer a virtual search, selection, or shelf when
  an operation does not require moving files.
- File-changing MCP calls propose plans for the operator to review in Skwir.
  Do not bypass a pending or rejected review with shell calls. Keep built-in
  private-folder exclusions intact.
- Without a window, read-only commands and plan previews can use
  `skwir cmd COMMAND JSON`; use absolute paths. Scripts with `--apply`
  are the operator's own actions, not an alternative to agent approvals.
- `skwird` indexes file names on demand. Searches can have freshness and
  coverage limits; check results before making irreversible decisions.
- Skwir is also the default desktop folder handler and Open/Save portal.
  Portal file choosers are controlled only by the user, not by agents.
- In Yazi, gp snapshots the current ordered view of playable media and
  starts MPV at the hovered item. It does not rescan or reshuffle the files.
- For noninteractive bulk metadata and filesystem inspection use fd, find,
  stat, rg, and the relevant Sinnix/Sinex tools. Never conflate mtime, btime,
  ctime and atime with acquisition or actual consumption history.

## Preparing a review

Use `query.list` before saving. Put an explicit `in:/absolute/root` in the
expression for `query.save`. Verify it in a dedicated window with
`query.search` and `as_is: true`, otherwise the previous pane filter can
silently narrow the results. Check `entries` for completion and compare the
actual paths, paging as needed. A headless `query.list` can confirm saved
definitions but cannot establish what a window displays.

A [catalog](../../../../docs/file-catalog.md) title can be a filename or
a collection judgment. Check inspection scope and current content before
copying a fact to a file. Keep uncertain groups virtual. For authorized
bulk metadata work, check active consumers, seeding, existing attributes,
backup and rollback first. Hardlinks share annotations. Adding or removing
an xattr changes ctime even when mtime stays fixed. Check the result in
Skwir with `tag:` and `comment:` queries.
