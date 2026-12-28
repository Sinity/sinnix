# Hosted sessions

`agentctl cloud` hands coding tasks to Codex and Claude Code sessions that run
at the provider, and keeps track of them for you and your agents. It uses the
signed-in `codex`, `claude`, `git` and `gh` of this machine. The provider owns
the session, its machine and its billing. AgentCTL owns what was sent and what
was seen of it.

```sh
agentctl cloud status                       # installed CLIs and logins
agentctl job start sinnix cloud -- codex polylogue --brief 'Check the parser and push the focused fix' --result-branch codex/parser
agentctl job start sinnix cloud -- claude sinex --brief 'Review the latest changes'
agentctl cloud list                         # what needs you, from recorded evidence
agentctl cloud refresh                      # look at the sessions now
agentctl cloud show session_01AbC
agentctl cloud send session_01AbC --message 'Also cover the empty file'
agentctl cloud ack session_01AbC            # seen; ask again when something is new
```

Every command takes `--json`. `cloud list --brief --json` gives the few fields
that a panel or another agent shows. The [Cloud page](noctalia-work.md#hosted-sessions)
of the desktop panel shows the same list, with buttons for a look, for opening a
session and for `ack`.

## What each provider lets you see

Checked with Codex 0.180.0 and Claude Code 2.1.355. `agentctl cloud status` says
what your installed versions can do.

|                            | Codex                                                                                                        | Claude Code                                                                        |
| -------------------------- | ------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------- |
| Start a task               | Yes, and its events arrive until the turn ends                                                               | Yes. The client returns once the session exists                                    |
| Message to a session       | Yes. It runs one turn and follows it                                                                         | Yes. The answer confirms that it is queued, nothing more. Needs 2.1.355 or later   |
| What a session does now    | Yes, by opening the thread for some seconds                                                                  | No. Its client does not say                                                        |
| It waits for a person      | Yes, the same way, or when the stream ends for this reason                                                   | No. Only the session's own page shows it                                           |
| The result branch          | Asked for in the brief                                                                                       | Claude picks one. It is found by the session address that Claude ends commits with |
| Pull request and checks    | From GitHub                                                                                                  | From GitHub                                                                        |
| Sessions started elsewhere | No usable list. `codex agents --cloud` leaves out threads without an interactive client. Adopt one by its ID | `cloud discover` finds those that pushed. `claude agents` lists local ones only    |
| Tokens of a turn           | If the client reports them. Zeros mean that it got no count                                                  | No                                                                                 |
| Model and effort that ran  | No, only what you asked for                                                                                  | No, only what you asked for                                                        |
| Cost and allowance         | No                                                                                                           | No                                                                                 |

Nothing here reads a browser, a provider's internal interface or a session's
conversation. To stop a session or to answer an approval, open it with the
address or command that `cloud show` prints. Cancelling an AgentCTL job stops
only the local client.

## Start a task

Project IDs resolve from the project registry. An explicit checkout path also
works. Use a GitHub origin and push the intended base before launch, because the
session sees GitHub and not your tree. `--dry-run` shows the routing and
contacts no provider. Keep secrets out of briefs and job arguments.

A hosted session can stop and wait for an approval that nobody gives. Each brief
therefore ends with the request not to wait and to report what was out of reach.
Name everything the work needs when you launch it, and pick an environment that
has it, so that the session needs no further repository or permission.

`--model` and `--effort` pass through to the CLI. Codex accepts a saved
environment ID with `--env`. Claude's CLI accepts a self-hosted pool ID
(`ccpool_…`) there. Pick a named Anthropic-hosted environment on the web.
Without an ID the provider chooses. Polylogue and Sinex share the
`polylogue-sinex-common` checkout and its `dev/cloud` setup.

Claude can also send data of yours with a task. Each launch turns that off
unless it asks for it, whatever was chosen earlier on this machine.
`--send-settings` allows your `CLAUDE.md`, rules, output styles, preferences
and permission rules. `--send-repository` allows an upload of local Git data
when Claude's GitHub app cannot clone the repository. Without it Claude asks,
nobody answers and the launch times out. The receipt records both under
`allowed`. The brief and the options you pass are always sent.

Claude creates a session only from an interactive terminal. AgentCTL gives the
client a pseudo-terminal, types nothing there and reads the session from its
closing lines. A question from the client, such as a login, waits until the
client is stopped after ten minutes. It is in the job log. Answer it once in
your own terminal.

A launch exits 0 when Claude submitted the task or the Codex turn completed. It
exits 3 otherwise, and the receipt says what is known.

### No second submission

The receipt is on disk before the client starts, and an uncertain submission is
never repeated. A retry of the same job finds the receipt of the first attempt
and returns it with `reused: true`. `--key KEY` gives the same protection to
separate launches: a repeat with that key returns the receipt, or joins it while
the first launcher still runs, and a different task under the key is refused.
A direct launch with no key is always a new submission.

Only a `rejected` submission runs again. For an `uncertain` one, look for the
session at the provider first. To submit it again anyway, start a new job or use
another key. `job start --idempotency-key` is the earlier guard against queueing
the job twice. The non-disposable agent pool keeps these clients outside the
compile turn.

## What needs you

`cloud list` reads the receipts, contacts nobody and puts the sessions that need
you first. It shows 20 of them. `--limit 0` shows all, and `--level review` only
those of one level. Each session has one level with a reason, a sentence and the
time of the evidence behind it.

| Level     | Meaning                                  | Reasons                                                                                                                                                       |
| --------- | ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `act`     | It waits for you or something went wrong | `waiting_for_person`, `turn_failed`, `checks_failing`, `nothing_pushed`, `submission_uncertain`, `submission_refused`, `message_uncertain`, `message_refused` |
| `review`  | Something is ready to look at            | `pushed`, `finished`                                                                                                                                          |
| `unknown` | The evidence does not say                | `not_checked`, `stale`, `silent`, `stream_lost`, `look_failed`, `not_reported`, `quiet`, `never_observed`                                                     |
| `working` | A turn ran when it was last seen         | `submitting`, `running`                                                                                                                                       |
| `settled` | Nothing to do                            | `merged`, `closed`, `branch_deleted`, `acknowledged`                                                                                                          |

Four questions have separate answers under `evidence`, each with its own time:

- `client`: does a local client still follow the session?
- `turn`: has the provider's turn ended?
- `work`: is there a new commit since the last message?
- `checks`: do the checks of exactly that commit pass?

None of them answers another. A client that exited says nothing about the remote
turn. A turn that ended may have pushed nothing. A pushed commit may be one of
several. A completed turn is not a finished task, so a new commit asks for a
review and never counts as success.

### When evidence is old

Nothing is looked at in the background, so read the times. `as_of` is when the
fact was seen. A turn that was running more than 30 minutes ago is `stale`. If
the last look failed, `looked` holds the reason and the older evidence stays.

A hosted session that asks for something can look like one that works: an
approval, a sign-in for a connector, access to another repository. Codex shows
this as `waiting_for_person` when its thread is opened. **Claude's client never
reports it.** The sign is `quiet`: a look at GitHub worked, an hour or more has
passed since the last message, and no new commit is there. Open the session's
page then. The question is at its end.

- Answer on the page. A message from here is queued, and it may not be read
  before the question is answered.
- Claude pauses the machine of an inactive session after a few minutes and can
  remove it later, with every file that was not pushed. A session that waits for
  the approval of a connector counts as inactive.
- If access cannot be given, tell the session to go on without it.

## Look now

`cloud refresh` looks at every session that is not settled, or at the ones you
name, and saves what it saw. It runs only when somebody asks. It sends no
message and changes no checkout.

- GitHub answers one or two questions per repository: the tip of each result
  branch, the checks of that commit and the pull request.
- A Codex thread is opened if the end of its turn is not known, or if you name
  it. That takes 5 to 15 seconds, and 30 for a running one. Four are opened at a
  time and twelve at most. The rest are listed under `skipped` and come first
  the next time.
- A Claude session gets the branch whose last commit names it, if there is
  exactly one newest. `result_source` is then `commit_trailer`. Anyone who can
  push can write such a line, so it is a claim. A branch that you asked for
  counts first as soon as it exists, and one that you name with `track` always.

It exits 3 if a look failed, and `failed` says which and why.

`cloud observe codex UUID` asks for the state of one thread and saves nothing.
`cloud check` looks at one result branch through Git alone, without `gh`.

## Send a message

`cloud send` queues one message in a session that has a receipt. It names the
session by its exact ID. The turn it causes uses your allowance and can change
and push the branch, and `--dry-run` shows this without sending.

The same message to the same session goes out once. A repeat returns the first
receipt with `reused: true` and a note, so an agent can try again after a lost
answer. To send the same words on purpose, name them with `--key`. A message is
kept as a digest and never as text.

| `submission` | Meaning                                                                                               |
| ------------ | ----------------------------------------------------------------------------------------------------- |
| `submitted`  | Codex started a turn for it, or Claude confirmed that it is queued                                    |
| `rejected`   | The client certainly sent nothing, for example because the session is archived. You can send it again |
| `uncertain`  | It may have arrived. Look at the session. AgentCTL does not send it again without a new key           |

While a launcher still follows a Codex thread, a message is refused, because two
clients would each hear the other's turn.

## Bring in other sessions

- `cloud discover PROJECT` lists the Claude sessions that the project's `claude/`
  branches name in their last commits, with the receipt of those already known.
  Claude Code writes that line in hosted and in Remote Control sessions, so a
  local session can be among them.
- `cloud adopt` keeps a receipt for a session that was started elsewhere. It has
  `kind: adopted` and `submission: external`, and no base, job or client, because
  AgentCTL saw none of them. The project is your statement. Adoption does not
  contact the provider. A result branch counts as changed from its tip at
  adoption. A session that already has a receipt keeps it.
- `cloud track RECEIPT BRANCH --head FULL_OID` names the result branch of a
  receipt that has none, once. Pass the commit ID that `cloud result` prints. The
  branch must be at that commit before and after the receipt is locked, and only
  later commits count as changes. Another branch is refused afterwards, and so is
  a receipt without a session or with a running launcher.

`cloud ack` marks what is known of a session as seen. It stays `settled` until a
new commit, a failing check, another turn or an unclear message is recorded.
`--mark` takes the `mark` of the row you looked at and refuses if something came
in between.

## History

`cloud export --output FILE` writes what is known of each session for another
tool, such as Polylogue, in the [exchange format](hosted-session-exchange.md).
AgentCTL keeps no usage history or prices of its own. An export contacts nobody
and holds no brief, message, title or local path. Repeat it as often as you like:
the importer counts nothing twice.

After you put back a snapshot of the whole file system, add `--new-store` to the
next export, once. The receipts cannot show such a rollback, and numbers that are
in use would come back with other content. Copies, ordinary restores and receipts
that you remove are [recognized](hosted-session-exchange.md#when-a-store-gets-a-new-name).

## Receipts

A launch or message prints its receipt as JSON on stdout. The client's own output
goes to stderr. Receipts are files in `~/.local/state/agentctl/cloud`, readable
only by you. They hold identities, states and times, and a digest of the request.
They never hold the brief, the message, the client's output or the session title.
`show` finds one by receipt ID, session ID, session URL or job ID.

| Field                    | Values                                                                                                                                                                     |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `submission`             | `submitting`; `submitted`: the client confirmed it; `rejected`: it certainly sent nothing; `uncertain`: the provider may or may not have it. `submission_reason` says why  |
| `turn.state`             | `running`, `completed`, `failed` or `blocked` from a Codex event; `disconnected`: the stream ended before one; `unobserved`: no turn event was seen, as always with Claude |
| `client.outcome`         | `exited`, `released` (stopped after it had submitted), `timeout`, `cancelled`, `failed` (its output could not be read), `lost` (the launcher died)                         |
| `launcher`               | Whether a local launcher follows the submission right now                                                                                                                  |
| `base`                   | Branch and commit of the checkout, and GitHub's tip of that branch, at launch                                                                                              |
| `activity`, `looked`     | The last answer about the session, and why the last look at it or at GitHub failed                                                                                         |
| `delivery`, `delivered`  | The last look at the result branch, and the last one that found a new tip                                                                                                  |
| `pull_request`, `checks` | The branch's pull request, and the checks with the commit they belong to                                                                                                   |
| `usage`, `usage_gap`     | The client's own token counters, or why there are none                                                                                                                     |
| `follow_ups`             | Later messages, each with a receipt of its own                                                                                                                             |
| `native`                 | The provider's own address or command to open the session                                                                                                                  |
