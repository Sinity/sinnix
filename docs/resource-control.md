# Resource control

Sinnix leaves memory, CPU and disk scheduling to the kernel and systemd. It
declares two limits of its own: an emergency memory ceiling on agent work,
and the Polylogue daemon's memory limit, from which the daemon sizes its
budget.

## The agent ceiling

Every kind of agent work runs below `agent.slice` in the user manager:
interactive agent CLIs (`agent-cli.slice`), their tool commands and MCP
servers (`agent-tool.slice`), and the agentctl job plane (`agent-ctl.slice`
and its per-pool children). `agent.slice` has `MemoryMax=16G` and
`MemorySwapMax=3G` (`flake/data/runtime-defaults.nix`). The swap limit is
part of the ceiling: zram's compressed pages are charged to no cgroup, so
without it agent work could fill the swap the desktop's cold pages live in.

The queue daemon and each job's wrapper are not agent work. `pueued.service`
runs in `app.slice`, and a job's wrapper is its child there; only the job's
command runs in a pool slice. A kill at the ceiling therefore never takes the
process that records a job's outcome or the daemon that holds the queue. The
two hold tens of megabytes: the wrapper never holds job output
([agentctl](agentctl.md)).

The figure holds two constraints. Agent work must stop before the whole
machine runs short: in the one whole-machine shortage on record (read from
Below) everything else held 11.1 GiB resident and 12.9 GiB swapped, kernel
and shared memory about 2 GiB more, and a zram of 16 GiB was full, which
left agent work about 13.8 GiB. And the ceiling must not bind on page cache
alone: at 12 GiB agent work lived at its limit reclaiming and re-reading
files (434 GiB reclaimed in 91 minutes, no kill, under 4 GiB anonymous),
which slowed measurements that re-read their archives. With zram the size
of RAM (31 GiB) the swap device no longer fills first, so the ceiling is
16 GiB and agent swap stays limited to 3 GiB. The 16 GiB depends on that
zram size: a smaller zram needs a lower ceiling.

## Activating changes to slices

`switch-to-configuration` stops a unit whose definition disappears from the
new generation, and a stopped slice ends everything in it, the desktop
session and every agent included. Slices declared once stay
declared (empty when they carry no settings); removing one is a `boot`
activation and a reboot. `switch` and `test-system` build the generation,
run `flake/activation-guard.py` on it, and refuse when its `dry-activate`
would stop or restart a slice, a user manager, a session scope, the display
manager, logind or the bus, or when a running slice's definition disappears
(both managers, compared from the two store paths). It also runs the user
manager's side without effect: the new generation's own user pass in its
dry-activate mode and Home Manager's `sd-switch --dry-run`, and refuses a
stop or restart of a user slice or scope, the session targets, the
compositor, a terminal or the bus, or of any unit whose cgroup holds an
agent CLI. Restarting a unit that is only `PartOf=graphical-session.target`
(the capture producers) does not end the session and passes. Ways in that
will restart (the keyboard remapper, the greeter, logind, `sshd`,
NetworkManager, the tailnet daemon) are printed first; after the activation
the operation checks that each one active before is active again and fails
loudly if not, and runs `flake/keyboard-probe.py`: the installed keyboard
remapper job, fed every letter key from a synthetic keyboard, must pass them
all. The remapper itself is never restarted by an activation, and it grabs a
keyboard only once no key on it is held (`hosts/sinnix-prime/input/`): a key
held at the grab stays pressed for the compositor and its later presses are
swallowed. In a planned reboot
window `SINNIX_SWITCH_ALLOW_DISRUPTION=1` lets it through.

A switch also starts units that a target wants and that are not running.
The user pass of `switch-to-configuration` would start the user targets
right after it reloads the user manager, before Home Manager has linked the
new generation, so a stopped Home Manager unit would start on its old
definition, and a keep-old unit such as the Polylogue daemon would then stay
on its old binary. The user targets therefore carry
`X-OnlyManualStart` (`modules/home-manager.nix`): Home Manager's sd-switch
starts the stopped units they want once the new units are linked, and its
activation then starts the targets, which starts the NixOS-declared user
units. With Home Manager's generation unchanged, a switch starts no user
unit through a target. The guard prints these starts in the switch's order:
system units, the user pass's own starts, Home Manager's, then the NixOS
user units.

Timers keep firing during a switch, and the guard does not list them. A
timer's unit starts on whichever definition its manager has loaded at that
moment (the old one until that manager's reload or Home Manager's relink),
runs once, and the next run uses the new one. The switch takes no lock such
a unit could hold. If the switch changes that unit while it runs, it
restarts it as it restarts any changed unit that is running.

At the ceiling the kernel reclaims page cache inside agent work, swaps its
cold pages to zram, and then kills the largest process inside agent work. A
job unit carries `OOMPolicy=kill`, so the whole job ends and agentctl reports
it `out-of-memory`. The kernel log line names the cgroup: `oom_memcg=` ending
in `agent.slice` means the ceiling, a missing `oom_memcg` means the whole
machine ran out.

The Polylogue daemon carries `MemoryHigh=10G` and `MemoryMax=12G`
(`hosts/sinnix-prime/default.nix`) because it sizes its engine's memory
budget from the limit it finds.

Nothing else is capped, weighted or protected: no `MemoryMin`/`MemoryLow`
guarantees, no per-pool or other per-service ceilings, no CPU weights, no OOM
score adjustments, no user-space out-of-memory killer. When the whole machine
runs out, the kernel's own killer takes the largest process.

The rebuild's evaluation runs in its own `nix-build.slice`, outside agent
work, so the ceiling never kills an activation. The Nix daemon and its
builders run in `nix-daemon.service` with Nix's default parallelism.

Each agent tool command or stdio MCP server started from an agent CLI runs in
a transient scope under `agent-tool.slice`. Systemd stops the scope and all
its processes when the agent's unit ends. The command keeps its environment,
working directory, PID, signals, and terminal. Short hooks and the status line
stay in the agent's unit; commands in queued jobs stay in the job's unit.
Agent CLI version and help queries and Codex's `app-server proxy` run in the
caller's unit.

## Queue

Pueue groups (`sinnix.services.agentctl.pools`) set how many jobs of a pool
run at once. `measure` runs one job at a time so a measurement has the host to
itself; `system-build` runs one so activations stay ordered.

## Swap and kernel settings

zram is the only swap, zstd, sized at all of RAM (31 GiB logical; the
module's default is half). It holds the browser's and idle sessions' cold
pages at about a third of their size: 12.6 GiB in 4.3 GiB of RAM on an idle
evening, and full at 16 GiB in every load check that day. Reclaim, swappiness, watermarks, dirty-page limits, the
multi-generation LRU and the block schedulers are the kernel's defaults. `/tmp`
is a tmpfs of the module's default size (half of RAM).

## PostgreSQL

PostgreSQL keeps 1 GiB of shared buffers in ordinary shared memory, charged to
`postgresql.service`. Reads outside shared buffers go through the
kernel's page cache. The pool is too small if, at steady state, the buffer hit
ratio in `pg_stat_database` (`blks_hit / (blks_hit + blks_read)`) falls well
below 99% while `pg_buffercache` shows most buffers at usage count 4-5 and the
unit's `workingset_refault_file` climbs.

The PostgreSQL maintenance database exposes `pg_stat_statements` for the
Sinex cluster. Compare statement read blocks and read time over one window
with the unit's physical device reads. PostgreSQL buffer misses also count
reads supplied by the kernel page cache. Use `pg_stat_io` to distinguish
client work from workers such as autovacuum.

### Live archive activation

Home Manager uses sd-switch's keep-old policy for Polylogue: switching
the workstation installs the unit configuration but never restarts its
existing process. For an intentional product or archive upgrade, verify
the live status, prepare the new archive and explicitly restart
polylogue-live.service only at the chosen cutover. Do not treat successful
activation alone as evidence of a running daemon upgrade. The service keeps
normal automatic recovery after an unexpected exit.
