# Managed scratch

Interactive sessions and the user manager use `/mnt/nvme-1tb/development/scratch` as TMPDIR.
Sinnix-prime mounts that directory from the Kingston NVMe.
It has `/tmp` semantics: it does not survive a reboot. A temporary file
belongs to the process that made it, and a boot ends every process. At boot,
before the owner has any session, `sinnix-scratch-reset` renames every
top-level entry except `claude-<uid>` into `/mnt/nvme-1tb/development/scratch/.previous-boot`, and
`sinnix-scratch-purge` deletes that directory in the background at idle I/O.
Both services require a private root-owned set-aside directory and refuse
mounts in it, including bind mounts. Purge removes Btrfs subvolumes and their
nested snapshots before deleting ordinary files without crossing filesystems.
After resolving a mount conflict, retry only `sudo systemctl start sinnix-scratch-purge`.
The reset's condition (no `/run/user/<uid>` yet) makes an activation on the
running system skip it.
Every AgentCTL job runs with a private TMPDIR that agentctl removes when the
job ends (`docs/agentctl.md`). Producers must honor inherited TMPDIR and keep
retained output outside it. The test runner uses a short fixture path under
`/tmp` to fit Unix domain sockets. The Gateway spools bounded Git reads in anonymous
files under `/tmp`. Yazi keeps generated thumbnail previews in the user
runtime directory.

`sinnix-tmp-sweep` runs every 15 minutes. It recognizes Nix devshell scratch
and these invocation directories:

- `sinnix-chatgpt-native.<pid>.<random>`
- `sinnix-chatgpt-download.<pid>.<random>`
- `sinnix-router-poll.<pid>.<random>`

## Claude Code session scratch

A Claude Code session owns three directories under
`/mnt/nvme-1tb/development/scratch/claude-<uid>/`: Claude Code's own
`<project>/<session-id>/` (background task output) and `s/<number>/` (the
session's scratchpad; the hook derives the number from the session ID), and
`session-tmp/<session-id>/`, which `agent-tool-command` makes the TMPDIR of
that session's tool commands and MCP servers. Temporary files made by tools
therefore land in a directory with a known owner instead of the shared root.

All go when the session ends. The `SessionEnd` hook
(`dots/claude/hooks/sessionend-scratch.py`) records the end in
`claude-<uid>/.ended/<session-id>` and starts a detached remover, so the
session's exit never waits on a deletion. Removers run one at a time; each
makes one pass over every session recorded as ended, with one snapshot of
the user's processes. A session whose `CLAUDE_CODE_SESSION_ID` a process
still carries, or whose files a process still uses (as its working directory,
as an open file or by a path in its command line), keeps its empty marker and is tried again when another session ends. Otherwise each
tree is renamed into `claude-<uid>/.released/` and deleted. The end marker
records the checkout and reason when Git cannot confirm that removal is safe;
later passes check again, so publishing the work releases the session. Uncommitted work keeps every tree. When the
common Git directory is inside one of them, a stash or any commit on HEAD
or another ref unreachable from remote-tracking refs keeps the session.
Remote-tracking refs describe the last observed remote state. The hook does
not contact the remote to verify its current contents. A linked worktree
can go when its commits remain on branches or remote
refs in the surviving repository.

A session that never reaches its end hook (killed, crashed) remains resumable
and keeps its scratch. Once it resumes and ends, the hook removes the trees.
Resuming an ended session clears its end marker through a `SessionStart`
hook, since the resumed claude process neither carries the session id nor
works inside its directories.
Other names under `claude-<uid>/` and other top-level `claude-*` folders have
no recorded owner; whoever names a folder removes it.

## PID-qualified producer scratch

The PID is the allocating shell's BASHPID, captured before invoking mktemp.
These producers remove their directory on success, failure and catchable
HUP/INT/TERM. A crash can leave a directory behind. The sweeper considers it
only after 24 hours and only when that PID is absent from `/proc`. PID reuse
retains the directory. It rechecks the PID, directory identity and age before
removal. The existing Nix policy retains its holder checks and ten-minute
floor for `nix-develop-*`.

The privileged scan checks process cwd, root, executable, descriptors, mapped files and
scratch environment variables, then drops to the selected owner for removal.
Incomplete process visibility refuses deletion. Symlinks and foreign-owned
trees and candidates containing mount points are retained.

Dry-run also proposes other top-level entries under the managed root and
immediate children of `/mnt/nvme-1tb/development/scratch/codex/` for owner classification after
seven days without a file modification. Real runs retain those unclassified
entries. Age and absence of holders do not establish disposability of reports,
research, recovery evidence or authored files. The `codex` container and
`claude-*` trees are never proposed; session trees follow the rule above.
Every nested `.git` is checked, including worktree gitfiles. Probes clear the
caller's Git context and retain unfinished index locks. Dirty, untracked
or ignored files, shallow or unreadable history, missing cached remote branches,
and commits reachable from HEAD, any local ref or reflog but absent from all cached
remote branches retain the whole candidate with a logged reason. This uses
cached objects and confirms custody against current branch heads with a
noninteractive, read-only `git ls-remote`. It never fetches. Unreachable remotes
or cached tips that cannot prove coverage against current remote heads retain
the tree, including after a force-push or branch deletion. A read-only
`git fsck --unreachable` also retains trees with unreferenced objects that
could contain the only copy of work outside refs and reflogs.

The owner's pueue queue and AgentCTL launch inputs protect scratch paths of
unfinished tasks, including running and paused Codex lanes whose processes
have no open scratch handle, in dry-run and real runs alike. The queue is read
after dropping to the owner; an unreadable queue or launch input retains every
candidate. Bare Git repositories require owner reconciliation.
The process holder scan also covers `AGENTCTL_SCRATCH`.

Run `sudo sinnix-tmp-sweep --dry-run --owner "$USER"` to list recognized deletion candidates and general review proposals,
logical bytes per tree, and a total reviewed count and decimal GB. Proposals
are labelled as requiring owner classification. Logical bytes are
not a physical reclaim estimate on reflinked or compressed storage.
The timer invokes real mode for the recognized devshell and PID-qualified
producer contracts only. Each verified tree is renamed to
`.sinnix-tmp-sweep-removing.<name>` in the same directory and then deleted,
so an interrupted deletion never leaves a partial checkout at its original
path to be mistaken for new work. The next run finishes such a tree after
the same holder, queue and mount checks, without consulting Git again.
Fresh holders or writes can race any snapshot-based scan; active producers
must keep scratch open or advertise it through their scratch environment.

Retained reports, handoffs and recovery evidence belong outside TMPDIR.
