# Desktop session restore

Run `sinnix reboot` from the logged-in desktop to save its current state and
reboot. If the snapshot service fails, the command exits before requesting
the reboot. A plain `systemctl reboot` uses the last successful snapshot.
The graphical session starts the snapshot timer, which runs once a minute.
Logging out stops the timer and the service.

The user manager runs `sinnix-desktop-restore.service` after Noctalia starts.
It can launch windows while the compositor is locked. It uses the newest
snapshot from the preceding boot recorded in the system journal. Restore
attempts run once per boot. A fresh boot with no matching snapshot records
that fact and starts no applications.

- Kitty reopens its OS windows, tabs, pane titles and saved directories.
  Hyprland puts the windows on their saved numbered workspaces when the
  process ID and window title identify the workspace. Each OS window is
  launched separately so its workspace can be assigned before it opens.
  Windows without a matched numbered workspace, including scratchpads, open
  on the default workspace and the receipt records the fallback. The
  compositor chooses the tile geometry.
- The captured shell resumes a foreground Claude Code or Codex conversation
  with `claude --resume <id>` or `codex resume <id>`. Restore uses the live
  Claude registry or the Codex process's open rollout file to identify a
  conversation. A shell opens when the original process had no identifiable
  conversation. A missing working directory falls back to the home directory.
- If Chrome was running, Sinnix launches `sinnix-chrome`. Chrome opens its
  previous tabs through its own session restore setting.
- The notification and receipt list interrupted AgentCTL jobs by job ID
  and numeric task ID. AgentCTL retries the same task only when its saved
  running attempt was killed, its launch and descriptor allow reboot retry,
  and the retained input is usable. Queued tasks stay with pueue. See
  [AgentCTL reboot recovery](agentctl.md#reboot-recovery).

The three latest snapshots and `restore.json` live under
`${XDG_STATE_HOME:-$HOME/.local/state}/sinnix/session/`. Files are private
because they contain terminal titles, paths, and conversation IDs. The
receipt records launch requests and job retries. Use the programs' own
clients to see what opened. The user journal records the restore service
result.

The restored conversations wait for input. In-flight agent turns, shell
state, scrollback, running commands, SSH sessions, unsaved editor buffers,
in-page browser state, and cached key unlocks end with the old processes.
Temporary files in `/tmp` disappear and boot sets agent scratch directories
aside. Kitty windows managed by the WeeChat scratchpad start through their
own service.

## Cutover

A migration that must stop the agent writers (for example moving a store
they write) runs through the session tool, so the interruption is planned:

```bash
sinnix-desktop-session cutover --sudo \
  --preflight 'test -d /new/store' --message 'Storage moved; continue.' \
  -- sudo -n /path/to/migrate --apply
```

The command runs its preflight commands, then starts a transient user unit
(`sinnix-cutover-<id>.service`, collected when it ends) and returns. The
calling agent is usually one of the writers, so the work cannot stay in its
process. Inside the unit:

1. Every preflight command runs again with the unit's own privileges and
   paths (`--sudo` adds `sudo -n true`). If one fails, no agent is touched.
2. A desktop notification names the migration and asks the operator not to
   resume the conversations by hand.
3. Each foreground Claude Code or Codex session in Kitty gets SIGTERM and
   `--grace` seconds (30 by default) to exit. A process that has already
   exited, or whose process ID now belongs to another process, counts as
   `already-exited`. A process that outlives the grace period is reported
   and left running, and the migration does not start.
4. The stopped sessions' terminals get a sane line discipline and leave the
   alternate screen, mouse reporting and Kitty keyboard modes.
5. The migration runs. Its outcome (`succeeded`, `failed` with the exit
   code, or `interrupted` with the signal) is recorded apart from each
   agent's stop and continuation outcomes.
6. A stopped conversation returns to its original foreground shell. If the
   pane is gone, the same Kitty instance can open a new tab. An occupied
   pane or changed owner prevents continuation. A lost reply is reported
   as `unconfirmed` and is never retried automatically. With
   `--reboot` and a successful migration the conversations are written into
   a snapshot taken before they stopped and the host reboots; the restore
   after login resumes them with the message.

While the unit runs, it holds a lock that ends with its process: the minute
snapshot skips instead of recording the stopped panes, and restored panes
open a shell instead of resuming. The receipt
`${XDG_STATE_HOME:-$HOME/.local/state}/sinnix/session/cutover-<id>.json`
keeps the last three cutovers. The migration owns its own preflight,
rollback and authority switch; a failed or interrupted migration leaves the
agents to continue against whatever authority it left in place.

## Returning to work

Use the launcher’s `w` prefix to search current Kitty panes and up to 40
AgentCTL tasks. The launcher rereads both sources on each query. A pane
belongs to a particular boot, Kitty process start and socket inode. A stale
selection requires choosing a current row. A task with a recorded attempt
opens that attempt’s log in a separate terminal. An unallocated attempt has
no log action. Neither action restarts a job.

Managed CLI sessions hold a shared lock on `sinnix-agent-writers.lock` in
the user runtime directory. The migration takes the exclusive lock after
stopping the selected agents and releases it before continuation. A competing
session makes the migration refuse to start. A manual launch during the copy
exits with status 75. Only the managed CLI holds the shared lock. Background children do not inherit it.

## Following delegated work

The Noctalia pulse shows recently active owners over all live owners.
A prompt, quota refusal or launch problem takes priority. Super+I opens the
overview. Choose **Work** to see owners, claims, running jobs and recent
results. Super+W searches these alongside existing terminals and conversations.
Watch opens a read-only terminal for the selected process. Detach with Ctrl-b d.
Logs opens the selected job attempt.

The overview samples once a minute and refreshes on open. Owner ages come from
model and tool events. A quiet turn has gone five minutes without such evidence
and might still be computing. A weekly refusal is the last observed outcome
for that owner, even if a newer account reading shows capacity. A background
task notification alone does not establish recovery. The job list shows up to
40 attempts, active first. Failure counts cover the last 15 minutes in that
selection. Pressure is Linux PSI, the percentage of the last ten seconds
during which at least one task stalled on the indicated resource.
