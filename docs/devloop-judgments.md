# Judgments of what followed a failed check

`agentctl devloop judge` answers narrow questions about how an agent used the
result of a failed check. The answers are advice for a reader. Nothing in
AgentCTL reads them back: they never permit, refuse, start, repeat or stop
work, and they do not rate agents.

```sh
agentctl devloop judge session                 # the calling session's newest failed check
agentctl devloop judge session SESSION --run devkit:17
agentctl devloop judge evaluate --days 21      # measured error on retained sessions
```

Each command prints one `devloop.judgment.v1` JSON document. `facts` are
measured and `inference` is judged. An inference names what answered (`by`)
and can abstain with a reason. For the failure itself use `job wait`,
`cargo xtask why RUN` or `devloop profile`; for whether agents look at
evidence at all use `devloop adoption`.

## Questions

| Question        | Asked when                     | Truth it is scored against                           |
| --------------- | ------------------------------ | ---------------------------------------------------- |
| `reliance`      | after the next attempt began   | an agent's reading of transcript excerpts            |
| `recurs`        | the next attempt has begun     | whether one of the same tests or errors failed again |
| `more_evidence` | the failed result arrived      | whether evidence was read before any change or check |
| `still_open`    | the conversation is summarized | whether the session came back to that failure        |

Reading a log is access. Reliance needs a step that rests on the finding:
the agent names it, or changes what it names. The last three truths are
proxies taken from what happened next, not judgments of whether it was right.

Read an answer as a description, not a finding. On retained sessions the
rules were not reliably better than always giving the most common answer, and
no paid model tried was better than a local method. `evaluate` prints the
current error beside that floor.

A repeat with the same input is a fact, not a question. The input is the
committed tree, the hash of uncommitted changes, the arguments and the
toolchain. An equal tree alone often hides changed files. A run whose
checkout changed underneath has no known input.

## What is read and what can leave

`devloop_episodes.py` joins the devloop index with the session's own
transcript and those of its delegated agents. It keeps only words from closed
lists, flags and capped counts. A path, a message or an instruction inside a
log has no representation in a state, so it can neither reach a provider nor
steer an answer.

A transcript row above 1 MiB is passed over in chunks. Plain transcripts are
entered by bisecting on time, compressed ones are read from the start. An
unreadable transcript is counted and left out.

Rules answer by default, without a network. `evaluate --model ID --max-usd N`
also sends the encoded states to an OpenRouter decision model through
`sinnix-llm router-decisions`, which records every request. The limit covers
all paid judgments of the last 30 days on this host. Each call is booked at a
ceiling before it is sent. Repeat `--model` to compare models on equal cases.
`--save FILE` keeps the extracted cases and `--cases FILE` reuses them, so a
comparison reads the transcripts once. Both files are private.

## The shadow hook

Claude Code runs `devloop-shadow.py` asynchronously when a turn stops. It
records rule judgments in `~/.local/state/devloop/judgments.sqlite` and shows
the agent nothing. It opens the transcript only when the index holds a failed
check that a later attempt has followed, reads at most its last 4 MiB, and
tries each failure once. An error leaves the session untouched.
