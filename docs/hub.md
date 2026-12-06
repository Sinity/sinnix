# The hub

`sinnix.services.hub` is the tailnet's web entry point to the workstation,
reachable from loopback and Tailscale and from nowhere else. It is one Caddy
user service, `sinnix-hub.service`:

| Port | What it serves                                                          |
| ---- | ----------------------------------------------------------------------- |
| 8880 | `/phone/*`: the phone app's live plane, proxied to the phone dispatcher |
| 8883 | `/reports/`: the published report site (`/realm/report/site`), as files |
| 8881 | Open WebUI, republished when its service is enabled                     |
| 8882 | ComfyUI, republished when its service is enabled                        |

The phone dispatcher (`sinnix-phone-dispatcher.service`, see
[phone](phone.md)) answers `/phone/*` over a Unix socket and runs the phone's
always-on telemetry receiver on its own tailnet port.

## Health notifications

`sinnix-health-sweep.timer` runs `sinnix-health sweep` once a minute as the
operator. It judges every surface in `/etc/sinnix/runtime-inventory.json`:
capture lanes against their freshness budgets, notified services and sockets,
mount usage, swap headroom and I/O stalls. A change confirmed by two sweeps is
appended to `/run/sinnix/health-transitions.jsonl` and announced as a desktop
and phone notice; an unresolved failure is announced again daily, and a
recovery only if its outage was announced. `sinnix status` lists every key
that is not healthy.

Each unit that declares `notifyOnFailure` runs
`sinnix-health emit-failure` from its `OnFailure=` and `ExecStopPost=` hooks.
The failure is a line in that hook's journal, a transition in the same ledger
and state, and a notice.

Swap at or above 75% while memory full PSI is still below 20 raises a notice:
past freezes started with swap nearly full while "available memory" still
looked healthy, so this is the warning that leaves time to act.

## Terminal capture

`sinnix-captured-shell` uses
`asciinema rec` to write `session.cast` alongside session and command metadata
under `/realm/activity/terminal/asciinema/YYYY/MM/DD/<session-id>/`. It records
input and output through an anonymous pipe to a separate writer with a bounded
256 MiB memory queue. The writer is a child process in its own session, so
closing the window does not cut it off mid-drain. Disk stalls do not
backpressure the recorder until the queue fills; exhaustion logs a warning and
blocks without dropping bytes. Session exit waits for the queue to drain, and
writer failures propagate as a nonzero launcher status. The queue is volatile:
a machine crash or forced writer kill can lose queued bytes, as with unflushed
filesystem buffers. It opens no browser stream or listening port.

The shell and the launcher never write under the capture root or run git, so
a stalled disk delays neither a new prompt nor a command. The shell hooks
print each event line into a second pipe; one session writer per terminal, in
its own session, creates the directory, appends the lines to `events.jsonl` in
order, queries the repository state at the start and the end, and is the only
writer of `session.json` (format `terminal-session-v1`) while it lives. The
launcher sends it the recorder's exit status over the same pipe and does not
wait for it. If no session writer is reading, the pipe write fails and the
shell and launcher write those files themselves.

## Access boundaries

- **Binding.** Caddy listens only on loopback and on this machine's
  `tailscale0` address, which a start-up step reads from the interface and
  checks against `tailscale status`. Each site block needs an explicit `bind`:
  without it Caddy merges same-port sites into one `0.0.0.0` listener. After
  editing the Caddyfile, check the result:

  ```bash
  caddy adapt --adapter caddyfile --config <file> | jq '.apps.http.servers | map_values(.listen)'
  ```

  Every listen entry must be an explicit address; a bare `":8880"` is a bug.

- **Host and Origin.** Requests with an unknown `Host` are refused before
  anything is served. Accepted names: localhost, loopback, the machine name,
  and its tailnet IP and DNS name. Republished frontends also refuse requests
  from other browser origins.
- **Firewall.** The ports are opened on `tailscale0` only
  (`networking.firewall.interfaces.tailscale0.allowedTCPPorts`).

The hub runs in the user manager because the phone dispatcher's socket and the
reports tree are operator-owned; no privileged port or extra permission is
needed.

## AI backends

The local AI backends start on first connection and stop when idle, so "idle"
is their normal state. See `docs/local-ai-activation.md`.
