# Hosted session exchange

This is the file format in which AgentCTL hands the history of hosted coding
sessions to another tool, such as Polylogue. The format is `hosted-session/1`.
[examples/hosted-session.jsonl](examples/hosted-session.jsonl) is a complete
synthetic file.

AgentCTL keeps the live state. The importer keeps the history. A file is
written when the operator asks for one, and it stays on the operator's
machine. Nothing uploads it.

## Lines

A file is UTF-8 with one compact JSON object per line. `schema` is always the
first key. Each line holds everything that one store knows about one session at
one moment, so a newer line replaces an older one. Files may be rewritten,
appended to, joined or imported again in any order.

| Field        | Meaning                                                                                                                               |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------- |
| `schema`     | `hosted-session/1`                                                                                                                    |
| `provider`   | `codex` or `claude`                                                                                                                   |
| `session_id` | The provider's ID in one spelling: a lowercase UUID for Codex, `session_…` for Claude. Claude's `cse_…` names the same session        |
| `store`      | Random ID of the private store that recorded this. It names no host or person                                                         |
| `revision`   | Whole number that grows with every change to this session in this store                                                               |
| `as_of`      | Time of the last change                                                                                                               |
| `origin`     | `launched`: this store submitted the first task. `adopted`: the session existed already                                               |
| `created`    | When the session began, as a [time](#times)                                                                                           |
| `project`    | The operator's short name of the project                                                                                              |
| `repository` | `OWNER/NAME` on GitHub                                                                                                                |
| `base`       | `branch` and `commit` of the checkout at launch                                                                                       |
| `turns`      | What this store submitted to the session, oldest first. Turns sent from elsewhere, for example the web, are not listed                |
| `activity`   | The last answer to "what is the session doing": `state`, `reason`, `observed` and `source`. States are those of [the reader][observe] |
| `deliveries` | [Result branches](#deliveries)                                                                                                        |
| `gaps`       | Why a field has no value. See [missing values](#missing-values)                                                                       |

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
- `session_total`: the whole session up to the end of this turn. Never add two
  of these. The latest one is the total. The difference from the previous turn
  is the turn's own use, unless a turn between them has no usage or a counter
  went down.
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
| `claude`                                     | No usage  | Its cloud commands report no counters                                                                   |

Codex adds up the tokens of one turn, starts again at zero for the next, and
reports zeros if it received no count ([SDK types][codex-sdk]). The parts of
the input follow [OpenAI's own calculation][openai-cache]. If one message led
to several turns, their counters are added up. If only some of them had
counters, the last ones are kept with the scope `unknown`.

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
| `before`       | Its commit when watching began. Null if it did not exist                                                                                               |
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

| Reason             | Meaning                                                  |
| ------------------ | -------------------------------------------------------- |
| `not_reported`     | The provider's client does not say                       |
| `zero_placeholder` | The client reported only zeros for a turn that had ended |
| `malformed`        | The client reported something unusable                   |
| `stream_lost`      | The connection to the provider ended first               |
| `running`          | The turn had not ended                                   |
| `not_observed`     | Nobody has asked                                         |
| `not_recorded`     | An earlier version did not keep it                       |
| `external`         | It happened outside this store                           |

## Importing

1. Skip and report a line that is not JSON or has another `schema`.
2. For each `provider`, `session_id` and `store` keep the line with the highest
   `revision`. Two lines with the same revision are the same line.
3. Join the stores of one session. Neither replaces the other. A turn `id`
   counts once.
4. Read unknown words as unknown, never as success. Ignore unknown keys.
5. A native transcript of the same session holds the same tokens. Count one of
   the two sources, never both.

New keys and new words can appear in `hosted-session/1`. A changed meaning gets
a new number.

### Local copies of a Claude session

`claude --teleport` copies a hosted session into the local history. The copy is
a transcript with an ID of its own. Its records name the hosted session in
`remote_session_change.url`, are marked `remoteSourced: true` and hold the model
and effort that were used. Join it to the hosted session by the ID in that URL.

AgentCTL never makes such a copy. It moves a conversation to this machine and
changes a checkout, so it stays a separate decision of the operator, for one
session whose details matter.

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

| Session                      | Turns | Tokens                                                                                                                                                                        |
| ---------------------------- | ----- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Codex `…000000000001`        | 2     | Total 30000 input with 24000 of it cached, 2000 output with 700 of it reasoning, and 1500 cache write in an unknown relation. The follow-up alone: 18000, 15000, 1200 and 400 |
| Codex `…000000000002`        | 1     | Unknown                                                                                                                                                                       |
| Codex `…000000000003`        | 1     | Unknown                                                                                                                                                                       |
| Codex `…000000000004`        | 0     | Unknown                                                                                                                                                                       |
| Claude `session_example0001` | 4     | 500 input, 4000 cache read and 600 cache write beside it, and 250 output, for one of the four turns                                                                           |
| Claude `session_example0002` | 0     | Unknown                                                                                                                                                                       |

## Privacy

A line never holds a prompt, message, title, URL, credential, account, host
name or local path. It does hold session IDs, repository and branch names,
commits, times and model names, so treat an exported file as private. The
example uses invented values only.
