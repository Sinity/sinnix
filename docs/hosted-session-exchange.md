# Hosted session exchange

This is the file format in which AgentCTL hands the history of hosted coding
sessions to another tool, such as Polylogue. The format is `hosted-session/1`.
[examples/hosted-session.jsonl](examples/hosted-session.jsonl) is a complete
synthetic file, and
[examples/hosted-session-accounting.jsonl](examples/hosted-session-accounting.jsonl)
holds the harder cases for [counting](#counting-once).

AgentCTL keeps the live state. The importer keeps the history. A file is
written when the operator asks for one or has turned on the
[capture](hosted-work.md#logs), and it stays on the operator's machine. Nothing
uploads it. The capture also delivers the conversations, as [logs](#logs).

## Lines

A file is UTF-8 with one compact JSON object per line. `schema` is always the
first key. Each line holds everything that one store knows about one session at
one moment, so a newer line replaces an older one. Files may be rewritten,
appended to, joined or imported again in any order.

| Field        | Meaning                                                                                                                                                                          |
| ------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `schema`     | `hosted-session/1`                                                                                                                                                               |
| `provider`   | `codex` or `claude`                                                                                                                                                              |
| `session_id` | The provider's ID in one spelling: a lowercase UUID for Codex, `session_…` for Claude. Claude's `cse_…` names the same session                                                   |
| `store`      | Random ID of the private store that recorded this. It names no host or person                                                                                                    |
| `revision`   | Whole number that grows with every change to this session in this store                                                                                                          |
| `as_of`      | Time of the last change                                                                                                                                                          |
| `origin`     | `launched`: this store submitted the first task. `adopted`: the session existed already                                                                                          |
| `created`    | When the session began, as a [time](#times)                                                                                                                                      |
| `project`    | The operator's short name of the project                                                                                                                                         |
| `repository` | `OWNER/NAME` on GitHub                                                                                                                                                           |
| `base`       | `branch` and `commit` of the checkout at launch                                                                                                                                  |
| `turns`      | What this store submitted to the session, oldest first. Turns sent from elsewhere, for example the web, are not listed                                                           |
| `activity`   | The last answer to "what is the session doing": `state`, `reason`, `observed` and `source`. States are those of [the reader][observe]. With `terminal`, `turn` says how it ended |
| `deliveries` | [Result branches](#deliveries)                                                                                                                                                   |
| `gaps`       | Why a field has no value. See [missing values](#missing-values)                                                                                                                  |

[observe]: cloud-observe.md#evidence

A submission that never led to a known session has no line. Whether it reached
the provider is a live question that stays with AgentCTL.

## Turns

A turn is one task or message. Its `id` is unique in every store and stays the
same when an interrupted submission is taken up again. A message that the
operator sends a second time on purpose is a new turn. A message that the
provider's client refused never reached the session and is not listed.

| Field         | Meaning                                                                                                                   |
| ------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `id`          | Identity of the turn                                                                                                      |
| `kind`        | `task` opened the session. `follow_up` was sent to it later                                                               |
| `submission`  | `accepted`: the provider's client confirmed it. `uncertain`: it may or may not have arrived                               |
| `outcome`     | `completed` or `failed`. `completed` means that the turn ended without an error, never that the task succeeded            |
| `times`       | `requested`, `accepted`, `started` and `ended`                                                                            |
| `model`       | `requested` and `observed`. A null `requested` left the choice to the provider. The request is never copied to `observed` |
| `effort`      | The same for the reasoning effort                                                                                         |
| `launched_by` | `harness` and `session_id` of the local agent session that sent the turn, or null                                         |
| `usage`       | [Token counters](#usage)                                                                                                  |
| `amounts`     | [Money and allowances](#amounts)                                                                                          |
| `gaps`        | Why a field has no value                                                                                                  |

`provider_ref` is a link to the provider's own record of the work:
`{"kind", "id"}` with the kind `turn`, `message` or `request`. The ID counts
within the provider and session. Null means that no link is known, and so does
a missing key in a line from before this key existed. The link is never derived
from the local `id` or from a time. No client reports one today, so AgentCTL
writes null with the reason `not_reported`.

## Times

A time is `{"at", "source"}` in RFC 3339 UTC. `local` is the clock of the
operator's machine when it saw the event. `provider` is a time the provider
stated. `session_id` was read from a version 7 UUID.

## Usage

`counters` holds the provider's own counters under their own names. Nothing is
subtracted or renamed, and a counter that was not reported is absent.
`reported_by` names the client output that they come from.

`scope` says what the counters cover:

- `turn`: this turn alone.
- `session_total`: everything the session had used when this turn ended, also in
  turns that this store never saw. It is one measurement of the whole session.
  Keep the last one as the total and do not divide it: how it falls on the turns
  is unknown. Never book the difference between two totals to a turn, because a
  turn from the web or another store can lie between them. A counter that goes
  down, different scopes or an unclear order make a conflict, never a negative
  amount.
- `unknown`: keep them and do not add them to anything.

`included_in` relates every counter that is not a total to the others. A
counter name means that this counter is already part of that one. `none` means
that it is counted separately. `unknown` means that nobody has established it,
so neither add nor subtract it.

To split the input, subtract from `input_tokens` the counters that are part of
it. While one of them is `unknown`, that remainder is not known either. Keep
`input_tokens` as a total that includes the cache.

What AgentCTL writes for each client:

| Client                                       | `scope`   | `included_in`                                                                                           |
| -------------------------------------------- | --------- | ------------------------------------------------------------------------------------------------------- |
| `codex exec --cloud --json` 0.180.0 or later | `turn`    | Cached and cache write input are separate parts of `input_tokens`. Reasoning is part of `output_tokens` |
| The same, older or of unknown version        | `unknown` | The same                                                                                                |
| `claude`                                     | No usage  | Its cloud commands report no counters. A [copy](#copies-of-a-claude-session) has those of each answer   |

Codex adds up the tokens of one turn, starts again at zero for the next, and
reports zeros if it received no count ([SDK types][codex-sdk]). The parts of
the input follow [OpenAI's own calculation][openai-cache]. If one message led
to several turns, their counters are added up. If only some of them had
counters, the last ones are kept with the scope `unknown`. A turn from before
AgentCTL kept counters gets them later, if its events were kept. That gives its
line a higher revision.

[codex-sdk]: https://www.npmjs.com/package/@openai/codex-sdk
[openai-cache]: https://developers.openai.com/api/docs/guides/prompt-caching

## Amounts

`amounts` separates three things that must never be added together or used in
place of one another. `value` is decimal text.

- `billed`: money that the provider says it charged.
- `allowance`: the share of a subscription allowance.
- `estimate`: the provider client's own price for the tokens at API rates.

AgentCTL computes no prices. That is the importer's work.

## Deliveries

| Field          | Meaning                                                                                                                                                |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `branch`       | Branch in `repository`                                                                                                                                 |
| `claimed_by`   | Who tied it to the session. `request`: the task asked for it. `operator`: a person named it later. `commit_trailer`: its last commit names the session |
| `before`       | Its commit when watching began. Null if it did not exist. With `commit_trailer` nobody saw it before, and the session's `gaps` say so                  |
| `head`         | Its commit at the last look. Null if it did not exist then                                                                                             |
| `changed`      | Whether `head` exists and differs from `before`                                                                                                        |
| `observed`     | Time of the last look. Null if nobody has looked, and then `head` and `changed` say nothing                                                            |
| `last_change`  | The last look that found a changed branch. It outlives a branch that is deleted after its merge                                                        |
| `pull_request` | `number` and `state` (`open`, `closed` or `merged`), or null                                                                                           |
| `checks`       | `state` (`passing`, `failing`, `pending` or `none`) of exactly `commit`, and when that was `observed`                                                  |

A pushed branch does not end a turn, and passing checks do not either. The end
of a turn, the state of the session, a push and the checks are separate facts
with separate times. That the local client exited is none of them and is not
in the file.

## Missing values

Null is never zero, never "no" and never a failure. `gaps` maps the name of a
field, with a dot for a nested one, to the reason:

| Reason             | Meaning                                                      |
| ------------------ | ------------------------------------------------------------ |
| `not_reported`     | The provider's client does not say                           |
| `zero_placeholder` | The client reported only zeros for a turn that had ended     |
| `malformed`        | The client reported something unusable                       |
| `stream_lost`      | The connection to the provider ended first                   |
| `running`          | The turn had not ended                                       |
| `not_observed`     | Nobody has asked                                             |
| `not_recorded`     | The store did not keep it, for example in an earlier version |
| `external`         | It happened outside this store                               |

## Importing

1. Skip and report a line that is not JSON or has another `schema`.
2. For each `provider`, `session_id` and `store` keep the line with the highest
   `revision`. The same line twice is one line. Two different lines with the
   same revision are a conflict: keep both as evidence, mark the session and let
   neither win silently.
3. Join the stores of one session. Neither replaces the other. A turn `id`
   counts once. Where one store has a value and the other a gap, take the value.
   `uncertain` is such a gap, and `accepted` answers it. Two different values for
   one turn are a conflict.
4. Read unknown words as unknown, never as success. Ignore unknown keys.

New keys and new words can appear in `hosted-session/1`. A changed meaning gets
a new number.

### Counting once

A native transcript of the same session holds the same work, so an importer that
has both can count it twice.

- If `provider_ref` links a turn to a native record and both cover exactly the
  same work, count the native counters, after removing their own duplicates.
  Report a difference between the two.
- The link alone does not show that they cover the same work. One native message
  can be a part of a turn.
- Without a link, or if the extent differs or is unclear, the two may overlap.
  Keep both, do not add them and mark the coverage as incomplete.
- A measured total stays beside its breakdown. The known turns can add up to
  less, because turns can be missing here.

### When a store gets a new name

`revision` orders the lines of one store only, and a number must never come back
with other content. AgentCTL remembers how far every receipt was at the last
export. If a receipt did not simply go on from there, the next export writes a
new `store`:

- The state directory was copied, or restored from a backup. The change time of
  a file shows it, which no copy can keep.
- A receipt has fewer changes than before, or as many at another time.
- A receipt was removed. A shorter line under the old name would take its turns
  out of the history.

Turn IDs belong to the receipts and stay the same. A turn in both stores counts
once, and the lines under the old name keep what the directory has lost.

A receipt that cannot be read starts no new store. Its session gets no line until
the receipt is readable again, so importers keep the last one. The export names
the receipt and the session and exits 1. Exports that overlap wait for each other
and write the same name.

**A snapshot of the file system that is put back whole cannot be recognized**, for
example one of Btrfs. The receipts, the remembered state and its change time all
go back together. After such a rollback run this once, before any other export:

```sh
agentctl cloud export --new-store --output FILE
```

Without it the store goes on with numbers that are in use. An importer still
reports equal numbers with different content as a conflict. A higher number
replaces the older line, and turns that only that line had are lost to it.

The revision also grows when a newer AgentCTL writes the same receipts in
another way. Equal numbers with different content therefore point to a fault or
to a rollback without this step.

## Logs

A line says what was submitted and what became of it. The conversation itself is a
log: a file in a second private directory, with the bytes that its source gave.
[`agentctl cloud capture`](hosted-work.md#logs) fills both directories. The host
chooses [where they are](hosted-work.md#settings).

```
sessions/PROVIDER/SESSION_ID/STORE.jsonl
snapshots/PROVIDER/SESSION_ID/RETRIEVED_AT-DIGEST12.jsonl       a log, or .md
snapshots/PROVIDER/SESSION_ID/RETRIEVED_AT-DIGEST12.jsonl.json  its description
```

- A file in `sessions` holds the newest [line](#lines) of one session from one
  store. A newer line replaces it.
- A log in `snapshots` never changes and is never removed. Each retrieval with other
  content is a file of its own, so a session can have many, of several kinds.
- `RETRIEVED_AT` is in UTC, as `20260105T100000Z`. `DIGEST12` is the start of the
  SHA-256 of the log.
- The description is written last. A log without one is unfinished: leave it alone. A
  file under a temporary name never ends in `.jsonl`, `.md` or `.json`.
- Directories have the mode 0700 and files 0600. A run creates both roots.

The description is one JSON object, `hosted-snapshot/1`. What is not known is left
out.

| Field                              | Meaning                                                                      |
| ---------------------------------- | ---------------------------------------------------------------------------- |
| `schema`, `provider`, `session_id` | As in a line. `schema` is `hosted-snapshot/1`                                |
| `retrieved_at`                     | When the content was as it is here, in UTC                                   |
| `digest`                           | `sha256:` and 64 hexadecimal digits                                          |
| `client`                           | `name` and `version` of the client that gave it                              |
| `method`                           | How it was retrieved, see below                                              |
| `completeness`                     | `start`, `middle` and `end`, each `complete`, `missing` or `unknown`         |
| `evidence`                         | In words: what is known to be missing, and how that is known                 |
| `running`                          | `true` if the session still worked at that time                              |
| `disconnected`                     | `true` if the client lost its connection before the end                      |
| `turn_id`                          | For the events of one Codex turn: the `id` of the turn in a line             |
| `base_digest`                      | For a tool file: the `digest` of the one history to which its ordinals refer |

Tell the kinds apart by the `schema` in the log where there is one. `method` is a
hint.

| `method`                                           | `schema` in the log               | The log                                                                                                          |
| -------------------------------------------------- | --------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `agentctl-submissions`                             | `agentctl-confirmed-submission/1` | One [confirmed message](#confirmed-messages) to a session of either provider                                     |
| `codex exec --cloud --json`, `agentctl-job-output` | None                              | The events of one Codex turn, one per line, as the client printed them                                           |
| `codex-typed-history`                              | `codex-typed-history/1`           | All turns and entries of a Codex thread, in one object on one line                                               |
| `codex-cloud-opaque-tools`                         | `codex-cloud-opaque-tools/1`      | The provider's own undecoded records of the tool calls in that history                                           |
| `codex-mcp-observed`                               | `codex-mcp-observed/1`            | MCP calls read from these records. The provider does not document their fields, so `status` is `inferred_fields` |
| `codex-export`                                     | None, `.md`                       | A Codex thread that its client wrote as Markdown                                                                 |
| `claude-teleport`                                  | None                              | Claude's own file of a [local copy](#copies-of-a-claude-session)                                                 |

Several logs of one session overlap, so join them by the provider's IDs and never by
position. An early log can hold what a later one lost.

- In a Codex history the thread, turn and item ID name an entry. The same entry can
  stand in an earlier history in an earlier state, such as a command at work. The
  later one counts. An `unsupported` entry has no ID, so take those of a turn from the
  newest history that has the turn.
- An `unsupported` entry is one that the client library does not type.
  `unsupported_category` names its kind, such as `mcp`, `web_search` or `compaction`,
  and is null or absent if that is unknown. A name that ends in `_unparsed` is a kind
  that the library knows, with content that it could not read. So
  `user_message_unparsed` stands for a message of the user that is missing here.
- The files of one reading have the same time, so their names do not tell which comes
  first. Look for the history of a tool file by its `base_digest`.
- The events of a turn have numbers of their own, such as `item_0`, and no ID of the
  turn. The confirmed message with the same `turn_id` leads to the turn of the history
  that holds its text. The counters in `turn.completed` are the same measurement as
  the `usage` of this turn in the line, so count them once.
- In Claude the `uuid` of a record names it in every copy, and copies of one session
  complement each other. An answer can be spread over several records with the same
  `message.id` and the same counters, which count once.

### Confirmed messages

One JSON object: `schema`, `provider`, `session_id`, `job_id`, `kind`, `queued`,
`text`, `sha256`, `receipt_sha256` and, if it is known, `turn_id`.

- The provider confirmed that it started the session or queued the message. That is no
  evidence that the session received or read it.
- `kind` is `launch`, `followup` or `external_launch`, a session that was started
  outside AgentCTL and has a receipt of its launch.
- `queued` is the time of that confirmation. `sha256` is the digest of `text`,
  `receipt_sha256` that of the receipt when this file was made. `job_id` is null for a
  launch without a job.
- `turn_id` is the `id` of the turn in a line and in the description of that turn's
  events. The events do not hold the message, so this file has it.
- More keys than these can be present. Files that end without a newline are complete if
  their description has the matching digest.

### Copies of a Claude session

`claude --teleport` copies a hosted session into the local history, under an ID of its
own. Records of the hosted session are marked `remoteSourced: true` and hold the model
and effort that were used. All others are local work or notes of the client.

- One record has both that mark and an attachment `remote_session_change` with the
  session's address. Only this binds a copy. Ordinary local conversations can hold such
  an attachment without the mark.
- A message that arrived during a turn can stand only in an attachment
  `queued_command`. It is a message if `commandMode` is `prompt`, and a notice of the
  client if it is `task-notification`. The same text as an ordinary user record is the
  same message.
- A `compact_boundary` replaces what came before it, and the summary after it is no
  message of anybody.
- `cost-state` is about the local session, which used no model. Its zeros say nothing
  about the hosted one. `sessionId`, `cwd` and `forkedFrom` are local as well: the
  directory is a clone that is gone, not the project.
- `session-owner` and `api-request-route` hold identifiers of the account. Do not show
  them.
- A copy never proves that it is complete, so no `completeness` here says so.

## The example

| Line | Shows                                                                                                                                                                                   |
| ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | A Codex session while its first turn runs                                                                                                                                               |
| 2    | The same session after the turn                                                                                                                                                         |
| 3    | The same session after a follow-up. Its counters are a synthetic session total, to test that an importer does not add them up. The branch, pull request and checks have their own times |
| 4    | Line 2 again, arriving late                                                                                                                                                             |
| 5    | A lost connection. The session reads `idle`, and the outcome is still unknown                                                                                                           |
| 6    | A completed turn with a zero placeholder, a session that waits for a person, and a branch deleted after its merge                                                                       |
| 7    | Claude: an accepted task, a queued message and an uncertain one. The branch was named later by the operator                                                                             |
| 8    | An adopted Codex session that is running                                                                                                                                                |
| 9    | An adopted Claude session with no times of its own                                                                                                                                      |
| 10   | The session of line 7 in a second store, with separate cache counters and all three kinds of amounts. No client reports this today                                                      |

After importing the file, in any order and any number of times:

| Session                      | Turns | Tokens                                                                                                                                                                             |
| ---------------------------- | ----- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Codex `…000000000001`        | 2     | A measured total: 30000 input with 24000 of it cached, 2000 output with 700 of it reasoning, and 1500 cache write in an unknown relation. How it falls on the two turns is unknown |
| Codex `…000000000002`        | 1     | Unknown                                                                                                                                                                            |
| Codex `…000000000003`        | 1     | Unknown                                                                                                                                                                            |
| Codex `…000000000004`        | 0     | Unknown                                                                                                                                                                            |
| Claude `session_example0001` | 4     | 500 input, 4000 cache read and 600 cache write beside it, and 250 output, for one of the four turns                                                                                |
| Claude `session_example0002` | 0     | Unknown                                                                                                                                                                            |

The second file has five more sessions. Each of them ends in its number:

| Session | Shows                                                                                                    | Result                                                                                 |
| ------- | -------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| 11      | Two turns, one with a `provider_ref`, and a third that only another store saw                            | 3 turns with 1000, 2000 and 4000 input. Their sum is a breakdown and may be incomplete |
| 12      | A session total that goes down                                                                           | 2 turns and a conflict. No total                                                       |
| 13      | Totals of 10000 and 26000 input, with a turn between them that reported nothing                          | 3 turns and a total of 26000. The 16000 between the totals belong to no turn           |
| 14      | Two different lines with the same revision                                                               | 1 turn and a conflict about its outcome                                                |
| 15      | A store and its restored copy. The turn `…06e` is in both, `…06f` only in the old, `…070` in the new one | 3 turns. 500 input for `…06e` count once, together with 700 and 900                    |

### A whole delivery

[examples/hosted-delivery](examples/hosted-delivery) holds both directories with a log
of every kind, as two captures write them, the first while a turn was at work. A
[test](../pkgs/agentctl/test_cloud_delivery.py) holds the code to these bytes and reads
them by the rules above. Git keeps no private modes, so these files are open, unlike
real ones.

| Session                      | Logs                                                                                                                              | After the import                                                                                                                                                                                                                                                                                                    |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Codex `…000000000021`        | Three confirmed messages, the events of their turns with the second broken off, and two histories, the later with both tool files | 4 turns with 4 messages. One of them was started on the web and is only in the later history. One command is at work in the earlier history and done in the later. Only the first turn has counters, and they are the same in its line and in its events. Of two tool calls without a type, the MCP call is decoded |
| Codex `…000000000022`        | A message that another tool collected, a Markdown export, and a history from before the categories, with its calls                | 1 turn with 1 message, which all three have. AgentCTL only adopted the session, so its line lists no turn                                                                                                                                                                                                           |
| Claude `session_example0021` | Four confirmed messages and three copies, two of them from after a compaction                                                     | 4 messages: one inside a longer record, one as a queued command and again as a record, one only as a queued command, and one in no copy. The notice and the summary are none. Five answers with 35 input, 10420 cache write, 25990 cache read and 290 output tokens                                                 |
| Claude `session_example0022` | None                                                                                                                              | A line, and no conversation                                                                                                                                                                                                                                                                                         |

## Privacy

A line never holds a prompt, message, title, URL, credential, account, host
name or local path. It does hold session IDs, repository and branch names,
commits, times and model names, so treat an exported file as private. The
example uses invented values only.

A log is the conversation itself, with everything that was said, read and written in
it. Its description holds no text from it.
