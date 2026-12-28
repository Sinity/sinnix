# Observing hosted sessions

`agentctl.cloud_observe.observe` reads the state of one hosted session through
the provider's installed CLI. It exists because `codex agents --cloud` leaves
out threads started with `codex exec --cloud`, so nothing else reports on a
submitted task after its stream closes.

```python
from agentctl.cloud_observe import observe

evidence = observe("codex", session_id, cwd=checkout, timeout=40)
```

`agentctl cloud observe` calls it for one session, and `agentctl cloud refresh`
for each Codex thread whose turn has no known end. Nothing calls it on a timer.
Each call opens the session once, so call it only for a session that someone
asked about. The session ID is the UUID that `codex exec --cloud` prints as
`thread id:`. Names and other spellings are refused with `ValueError`, because
Codex could resolve them to another thread.

## What a call does

It runs `codex resume --cloud --no-daemon … ID` in its own tmux server. The
server has a private socket in a short directory under `XDG_RUNTIME_DIR` or
`/tmp`, no user configuration and no attached client. No other tmux server is
contacted. The only options passed besides the ID select what Codex shows in
its title and footer.

No prompt or key is sent. tmux answers Codex's terminal queries, such as the
cursor position. The client is ended with SIGKILL, since one that is asked to
exit may offer to stop its task. The hosted task continues.

`timeout` bounds the attachment to at most an hour, and closing can take a few
more seconds. Loading took 5 to 15 seconds in practice. If the observer itself
is killed, its tmux server exits 30 seconds after the timeout.

## Evidence

The result is a JSON-safe dictionary without prompts, messages, titles or
screen text.

| Field                | Meaning                                                      |
| -------------------- | ------------------------------------------------------------ |
| `state`              | One of the states below                                      |
| `reason`             | Why no better state is supported, or `null`                  |
| `turn`               | `completed` or `error` with `terminal`, otherwise `null`     |
| `identity_confirmed` | The title and the footer both name exactly this session      |
| `client_state`       | The last state word the client reported, kept for diagnosis  |
| `client_exit_code`   | Set if the client exited by itself. It says nothing of tasks |
| `observed_at`        | UTC time at the end of the observation                       |
| `elapsed_seconds`    | Duration of the call                                         |

| State          | Established by                                                      |
| -------------- | ------------------------------------------------------------------- |
| `unavailable`  | No usable client, sign-in, access or confirmed identity             |
| `not_loaded`   | The client ran but did not show a settled thread before the timeout |
| `disconnected` | The client exited after loading, or it shows a connection notice    |
| `active`       | A turn was running at the timeout                                   |
| `blocked`      | The turn waits for a person, for example for an approval            |
| `idle`         | The thread is loaded and no turn is running                         |
| `terminal`     | A turn was seen running and then ended, during this one attachment  |

**`idle` is not success.** Codex reports a completed, failed or interrupted
turn as `idle` when the thread is opened afterwards. Most finished tasks read
this way. `terminal` needs the end of the turn to fall inside the attachment,
so an `active` session is watched until the timeout. Use a longer timeout to
wait for the end. Even `completed` means only that the turn ended without an
error. Check the published work to learn whether the task was done.

## Sources

Two terminal control sequences carry the state, and they have to agree:

- the window title, set to the thread ID and the run state;
- OSC 7501, `state=idle|working|blocked|done|error`.

Codex writes both itself and removes control characters from messages, so text
in a conversation cannot produce them. The title is cut to 29 characters of the
ID. The full ID must therefore also appear in the footer, in the last rows of
the screen. An approval dialog covers the footer, but Codex draws it once
before that.

Other screen text can only lower a result. A connection notice in the first
column gives `disconnected`, because the title keeps its last value after the
connection is lost. The client's error text is read only if it exited before
opening a thread, to tell `signed_out`, `session_not_found`, `access_denied`
and `unsupported_client` apart from `client_exited`.

## Limits

- Claude always gives `unavailable` with `unsupported_provider`, and `claude`
  is not run. Attaching with `--cloud ID` can be disabled, and `--teleport ID`
  copies the session to this machine. Only the [capture](hosted-work.md#readers)
  does that, if the host turns it on.
- The sequences were checked with codex-cli 0.180.0. A version without them
  gives `not_loaded`, never a guess.
- Codex refuses to disable hooks for a cloud session. The owner variables that
  Sinnix hooks act on are removed from the client's environment.
- A hosted session that nobody has confirmed as lost can keep its last state
  for the length of the attachment. Each call attaches again.
