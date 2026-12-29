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
| Its conversation           | The events of a turn that AgentCTL follows. All of it with a [reader](#readers)                              | Only through a local copy, which a [reader](#readers) can make                     |
| Model and effort that ran  | No, only what you asked for                                                                                  | No, only what you asked for                                                        |
| Cost and allowance         | No                                                                                                           | No                                                                                 |

Nothing here reads a browser. Only `cloud capture` reads conversations, for the
[logs](#logs). To stop a session or to answer an approval, open it with the address
or command that `cloud show` prints. Cancelling an AgentCTL job stops only the local
client.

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
answer. To send the same words on purpose, name them with `--key`. A receipt has
only a digest of its message. The text of a confirmed one is kept for the
[logs](#logs).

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

## Logs

`agentctl cloud capture` collects the conversations of hosted sessions, with their
tool calls and results, in a private directory from which another tool such as
Polylogue reads them. It delivers each log byte for byte as its source gave it and
never changes or removes one, so an early log stays beside a later one that lost
its start. The [format](hosted-session-exchange.md#logs) of the directory is
described there. Each run also brings the lines of `cloud export` up to date.

```sh
agentctl cloud capture --dry-run      # what is there and what would be read; writes nothing, asks nobody
agentctl cloud capture                # one run, as the timer does it
agentctl cloud capture session_01AbC  # the same, and read this session from its provider now
agentctl cloud show session_01AbC     # says among other things whether its log is kept
```

A session's log is `captured`, `partial` or `missing`. `cloud show`, `cloud list`
and the Cloud page of the desktop panel say why. An unavailable, compacted or
unfinished log has a reason of its own and is never shown as captured. Showing
this contacts nobody.

| Source                                                                         | Provider | What it lacks                                                                                                                         |
| ------------------------------------------------------------------------------ | -------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| The text of each task and message, once the provider confirmed it              | Both     | Whether the session read it                                                                                                           |
| The events of a turn that AgentCTL followed                                    | Codex    | The message that started the turn, and all other turns                                                                                |
| The stored history of a thread, from the [reader](#readers) or an earlier read | Codex    | The text of the reasoning. An entry that the client library does not know keeps its place, and its category if the provider names one |
| Threads that the client exported as Markdown                                   | Codex    | Tool calls, if the export has no such section, and all IDs, times and token counts                                                    |
| Copies that `claude --teleport` made, from Claude's local history              | Claude   | What was compacted before the copy. A copy can lack more without saying so, so a session with copies is always `partial`              |

The first run also looks for what older sessions left: the text of a task in the
input of the job that sent it, and the events of a turn in the job's output. A text
counts only if it gives the digest in the receipt. A receipt from before AgentCTL
kept token counters gets those that the events of its turn hold.

A copy belongs to a session only if one of its records is marked `remoteSourced`
and holds that session's address. A copy that names none or two is kept in
`~/.local/state/agentctl/cloud/unbound` and listed. Each message that was confirmed
before a copy was made is looked for in it, and `cloud show` says how many are in no
copy of the session.

### Readers

Without a reader a run uses only what is on this machine. Two readers can ask a
provider. Both are off, because each goes further than the rest of `agentctl
cloud`, and to turn one on is your own decision.

- **Codex** reads every turn and entry of a thread. OpenAI documents no way to read
  a hosted thread. The app server's `thread/read` and `thread/items/list` are
  documented for stored threads, without a way to name a hosted one. The reader is a
  small program around the client library of the released Codex 0.180.0, which the
  client itself uses for hosted threads and which its source calls internal. It calls
  the two functions that list turns and entries. It uses the login that the client
  saved and never renews it, so nothing is read with an expired login until you use
  the client again. It refuses accounts of business, enterprise, education and unknown
  plans, because it cannot load the settings that an organization can set for them.
- **Claude** lets Claude's own client copy a session with `claude --teleport`, the
  only documented way to get its conversation. That starts a signed-in client. It
  runs in a clone made for this one copy, in plan mode, without tool servers, your
  own hooks or Remote Control. The hosted session gets no message. If the client does
  not write its copy by itself, the reader types the local command `/branch` into the
  empty input line, which asks no model. It answers no question and ends the client
  and the clone in every case. The copy stays in Claude's local history. If it ever
  shows that a model was used, the reader stops until you name a session to capture.

A run reads six Codex threads and three Claude sessions at most, one after the
other, and ends after 20 minutes. `--limit` and `--minutes` change this and `--all`
lifts it. The next run goes on with what is left.

| A session is read again         | Codex                                                                                                  | Claude                                                         |
| ------------------------------- | ------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------- |
| Something new was recorded      | In the next run                                                                                        | An hour after the last copy at the earliest                    |
| Its last log ends within a turn | After an hour, later after up to 8 hours                                                               | After an hour or as long as it was quiet, up to two quiet days |
| It was quiet                    | After a day, then each time after as long as it has been quiet. A turn may have been started elsewhere | Not at all                                                     |
| It could not be read            | After an hour, doubling up to a week                                                                   | The same                                                       |

If a provider refuses, for example because of a rate limit, its reader rests for
half an hour, doubling up to a day. `cloud list` says since when nothing could be
read, and why.

A run exits 0 if it did its work, whatever single sessions lack. It exits 3 if the
directory cannot be written, or once if a reader needs somebody. A cause that can
pass by itself, such as an expired login, counts after six hours. On the timer this
gives the usual failure notice.

### Settings

The host's configuration sets all of this under
`sinnix.services.agentctl.cloud`:

| Option                                          | Default                                | Meaning                                                                                  |
| ----------------------------------------------- | -------------------------------------- | ---------------------------------------------------------------------------------------- |
| `sessions`, `snapshots`                         | Below `~/.local/state/polylogue/cloud` | The two directories. Nothing else names them                                             |
| `sources.submissions`                           | None                                   | Folder of confirmed messages that were collected before                                  |
| `sources.codexExports`                          | None                                   | Folder of Markdown exports, `UUID/NANOSECONDS.md` with `.meta.json`                      |
| `sources.codexManifest`, `sources.codexTools`   | None                                   | Manifest that names one stored history per thread, and the folder of their tool records  |
| `sources.claudeClones`                          | The runtime and the job scratch folder | Only copies made in clones below these are found. Claude's whole history is not searched |
| `readers.codex.enable`, `readers.claude.enable` | Off                                    | [Ask the provider](#readers)                                                             |
| `capture.enable`                                | Off                                    | The timer `agentctl-cloud-capture`, every half hour                                      |

`sinnix.services.polylogue.cloud.enable` lets Polylogue read the two directories. It
is off as well and needs a Polylogue that knows the settings `cloud.sessions` and
`cloud.snapshots`.

### First use on a machine

Set the sources, and leave both readers and the timer off. The settings can be
tried before a switch. In the checkout with the new configuration:

```sh
export AGENTCTL_CONFIG=$(nix build --no-link --print-out-paths '.#nixosConfigurations.sinnix-prime.config.environment.etc."sinnix/agentctl.json".source')
agentctl() { nix run .#agentctl -- "$@"; }
```

After the switch these two lines are not needed. The three steps:

```sh
agentctl cloud capture --all --dry-run   # 1. the inventory
agentctl cloud capture --all             # 2. the backfill
agentctl cloud capture --all             # 3. again: "new: nothing"
```

1. The inventory lists each session with the logs that are there, what it would then
   lack and why. It writes nothing and contacts nobody, also with a reader on.
2. The backfill delivers all of it. It can be stopped and started again.
3. The second pass must change no file. This prints the same before and after it:

   ```sh
   find ~/.local/state/polylogue/cloud -type f -printf '%P %s %T@\n' | sort | sha256sum
   ```

Then turn on one reader at a time and try it with one session, `agentctl cloud
capture SESSION`, before the timer. With a reader on, a session that went on in the
meantime gives a new log, which is no fault of the second pass.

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
