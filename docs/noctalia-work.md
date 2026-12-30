# Native Work rows

The Work launcher lets the operator return to a terminal, a hosted
conversation or a specific attempt of a queued job. Typing filters one
inventory request at a time. Missing readers and omitted jobs must be
visible. A conversation is a destination. Its remote activity is unknown.

Selecting a row must revalidate its identity before focusing it. Terminal
identity includes the boot, process start, socket and Kitty window. A
conversation belongs to one browser incarnation, page and exact URL.
A restart, navigation or reused window number must never retarget an old
selection by title or working directory. If the destination is stale, tell
the operator and require a fresh selection. A process can still exit between
validation and focus.

Job logs belong to one task, launch and attempt. The launcher must never
substitute a retry or take ownership of a job. Dismissing it leaves jobs
running. Work leaves existing keyboard shortcuts and personal capture alone.

## Finding your way

Click the activity indicator or press **Super + I** to open the overview.
The fraction counts working owners out of all owners. The bell and
**!** count owners that need you, **failed** the jobs that failed in the last
15 minutes. An owner without recorded progress for five minutes shows for how long. **wait** counts queued
and waiting jobs. A plus marks an incomplete queue reading.

Click **to review** for just the owners needing attention. **Show all**
includes the rest. The overview's **Logs** beside a failure opens that
attempt directly. The failure count opens recent results, failures first.

In **Owners**, **Jobs** or **Recent results**, type to filter across all
pages. Words can match in any order. When one verified row remains,
press **Enter** to watch the owner or open the job logs. **Clear** resets
both the search and the attention filter. **Previous** on the first page
wraps to the last page.

**Owners** shows assignments and recent events. **Watch** opens the selected
process read-only. Where an explicit wait identifies one job, **Job logs**
opens that attempt. Dependencies show the blocking task numbers. **Jobs**
separates active work from recent results and shows elapsed time and log
modification age. A quiet log alone says nothing about completion.

**Runs** lists transient user services separately from AgentCTL, owner and
desktop application units. An active/exited service has stopped running.
Frozen services are also excluded from the running count. **Journal** filters
by invocation so a later run under the same name cannot replace it.

The overview shows available RAM and free space on the development NVMe
and Realm. **Health** adds total RAM and free root space. Stall percentages
are Linux PSI “some” averages over ten seconds. Memory stalls of 10% or more
highlight the RAM percentage. A failed overview refresh marks retained data stale and
disables Watch, Logs and Journal until readings recover.

## Hosted sessions

**Cloud** lists the Codex and Claude sessions that run at their providers. They
have their own page, their own cloud sign in the bar and one line on the
overview, because the other numbers there count work of this machine. **!** counts
the hosted sessions that need you, **review** those with new work. The sign is
hidden while no session is open.

The page reads what AgentCTL recorded on this machine, once a minute with
everything else. That contacts no provider. **Look now** is the exception: it
opens the known Codex threads and reads GitHub once, sends no message, and says
how many sessions gave no answer. The time on a row is the time of its evidence.

A row answers four questions apart: whether the client that started it is still
connected, what the turn does, what was pushed, and what the checks say about
exactly that commit. `unknown` means that nobody could tell. Claude never reports
whether a session runs, so its rows say more only once it pushes.

At its end the row says whether this machine keeps the session's log: `captured`,
`partial` or `missing`. Point at it to read why, and from when the last log is. A
click shows the whole record. The row says nothing of logs before the first
capture on this machine, or when the submission named no session.

| Button               | What it does                                                                                     |
| -------------------- | ------------------------------------------------------------------------------------------------ |
| **PR** or **Branch** | Opens the pushed work on GitHub                                                                  |
| **Open**             | Claude: its page in Chrome. Codex: `codex resume --cloud` in a terminal                          |
| **Record**           | Shows the receipt of a submission that named no session                                          |
| **Seen**             | Settles the row until something new is recorded. It is refused if something new is known already |

The numbers at the top filter by state. Settled sessions show only there. Type to
filter by project, provider, branch or text, and press **Enter** to open the only
match. The filters look at every session, and the page draws at most 40 matches.
Its last line says how many others there are in each state, and **Full list**
shows them in a terminal. `/w` lists the open sessions as **Cloud** rows, and
`/s hosted` opens the page. [Hosted work](hosted-work.md) describes the states and
the commands.

## Allowances and other readings

The two percentages show each provider's lowest recently observed remaining
window. A dash means there is no recent unexpired reading. The panel shows
the windows, reset times and observation times. Codex reports on turns.
**Sync Claude** asks the existing usage client for a fresh reading.

The API figures estimate costs for the last 30 days of direct calls indexed
by Polylogue. Calls from other clients and unindexed calls are outside that
total. The credit buttons open the providers' billing pages for actual
balances and grant expiry. Under each estimate is the latest result found
in recent capture tails (up to 24 hours). An error describes that call,
not every key or organization. Opening the overview makes no model requests.

Local status refreshes every minute and on opening. **Details** inspects
a source inside the panel. **Full status** opens its native client. System
units and health checks can describe the same failure. Sinex reports local
capture separately from daemon health. Its storage forecast extrapolates
recent consumption, which can change sharply during a large import.

| Shortcut                                        | Launcher | Destination                                                                       |
| ----------------------------------------------- | -------- | --------------------------------------------------------------------------------- |
| Super + / or right-click the activity indicator | `/k`     | Search live bindings by key or description. Enter copies the chord.               |
| Super + Shift + /                               | `/`      | Browse search providers                                                           |
| Super + W                                       | `/w`     | Work destinations                                                                 |
| Super + P                                       | `/p`     | Project terminal, agent, editor or Skwir. Try `/p skwir sinnix`.                  |
| Super + E                                       |          | Skwir. Add Shift for Downloads.                                                   |
| Super + D                                       | `/s`     | Desktop actions, including direct searches for Sinex, Polylogue and system health |
| Super + D                                       | `/b`     | Bookmarks and browser history                                                     |

The bar reads grant balances every 15 minutes and on **Refresh credits**. It uses
temporary background tabs in the shared Chrome profile and closes them after
reading the visible billing tables. The times beside balances show successful
reads. A failed update marks the previous amount stale. Use the credit links
to check the selected organization or sign in again.

**How do I…** offers a metered OpenRouter lookup. Only pressing **Ask
OpenRouter** sends the text and matching public binding descriptions.
The question and response are captured by the normal direct API client.
The result can open local key search. It cannot execute the suggested
action. Use **Super + /** for private, local search.
