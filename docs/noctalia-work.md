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
Its number counts working sessions. A waiting count takes priority.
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

The bar reads grant balances every 15 minutes and on **Refresh**. It uses
temporary background tabs in the shared Chrome profile and closes them after
reading the visible billing tables. The times beside balances show successful
reads. A failed update marks the previous amount stale. Use the credit links
to check the selected organization or sign in again.

**How do I…** offers a metered OpenRouter lookup. Only pressing **Ask
OpenRouter** sends the text and matching public binding descriptions.
The question and response are captured by the normal direct API client.
The result can open local key search. It cannot execute the suggested
action. Use **Super + /** for private, local search.
