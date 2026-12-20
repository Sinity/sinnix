# Resource control

Ordinary builds can use idle CPU, memory and swap. The desktop gets
priority during contention. Sustained stalls on the host and in applications
trigger selective termination of disposable work. F9 stops that work on demand.
An operation can also declare [unit properties](agentctl.md).
`verify_job_limits` exercises derived memory limits and explicit I/O limits in a test job. The filesystem
index uses [DuckDB's own resource settings](filesystem-index.md).

## Where things run

In the user manager, every kind of agent work runs below `agent.slice`:
interactive agent CLIs (`agent-cli.slice`), their tool commands and stdio MCP
servers (`agent-tool.slice`), the AgentCTL job plane (`agent-ctl.slice`
and its per-pool children, [agentctl](agentctl.md)), and the shared Rust
compiler cache (`sccache.service`). Its siblings are the
operator's: `app.slice` (applications, the browser, terminals, the Polylogue
daemon), `session.slice` (compositor, Xwayland, PipeWire), `desktop.slice`
(the desktop shell) and `background.slice`. On the system side, `user.slice`
holds the user manager and `system.slice` the system services, PostgreSQL and
the Sinex daemon among them.

Each agent tool command or stdio MCP server started from an agent CLI runs in
a transient scope under `agent-tool.slice` (`scripts/agent-tool-command`).
Systemd stops the scope and all its processes when the agent's unit ends. The
command keeps its environment, working directory, PID, signals, and terminal.
Short hooks and the status line stay in the agent's unit. Commands in queued
jobs stay in the job's unit. Agent CLI version and help queries and Codex's
`app-server proxy` run in the caller's unit.

Claude Code uses its shell prefix. For Codex, Zsh enters the scope at
startup, before expanding any filenames. The tool call ID identifies plain
`zsh -c` calls as well as login shells. To check a live agent, ask it to run
`cat /proc/$$/cgroup` directly. Its tool shell should show a scope below
`agent-tool.slice` while the supervising CLI stays in `agent-cli.slice`.

A `systemd-run --user` issued from agent work lands in agent work too.
`~/.local/bin/systemd-run` (`scripts/agent-systemd-run`) adds
`--slice-inherit` when the caller is under `agent.slice` and names no slice,
so the unit runs in the caller's slice (`agent-tool.slice` for a tool command,
the pool's slice for a job) with agent work's OOM score. A call that names a
slice (`--slice`, `--slice-inherit`, `-p Slice=`) passes unchanged: a
deliberate exception, such as an approved offline index build in `app.slice`,
is visible because it names its slice. Outside agent work the wrapper is the
system's binary.

The rebuild's evaluation runs in its own `nix-build.slice`, outside agent
work, so nothing done to agent work stops an activation. The Nix daemon and
its builders run in `nix-daemon.service` with Nix's default parallelism.

## Memory protection

A cgroup's `memory.low` gives its working set a preference during reclaim.
The effective protection depends on the allowance along the whole path.
With `memory_recursiveprot`, children share the part of their parent's
protection they do not claim explicitly, in proportion to their use.
The declarations in `flake/data/runtime-defaults.nix`,
`modules/profiles/workstation.nix` and `hosts/sinnix-prime/default.nix`
cover the whole path for each group.

| cgroup                                               | `MemoryLow`                      | what it covers                                                                                                        | measurement                                                                                                                                                                                                              |
| ---------------------------------------------------- | -------------------------------- | --------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `user.slice`, `user-1000.slice`, `user@1000.service` | 11.5 GiB                         | the sum of the three user slices below, so none is left over for agent work                                           |                                                                                                                                                                                                                          |
| `app.slice`                                          | 10 GiB                           | the Polylogue daemon's claim plus the share left to applications                                                      | browsers held about 1.7 GiB resident and 2.1 GiB swapped, terminals under 0.5 GiB                                                                                                                                        |
| `polylogue-live.service`                             | 6 GiB (claim within `app.slice`) | the daemon's working set                                                                                              | idle heap about 3.9 GiB plus about 2 GiB of hot file cache; peak 6.3 GiB after a restart; anon 0.6 to 7.0 GiB over three days. Unprotected, it refaulted about 22 GiB of swapped heap in its first hour under agent load |
| `session.slice`                                      | 1 GiB                            | compositor, Xwayland, PipeWire                                                                                        | peak 0.9 GiB                                                                                                                                                                                                             |
| `desktop.slice`                                      | 512 MiB                          | desktop shell                                                                                                         | peak 0.41 GiB                                                                                                                                                                                                            |
| `system.slice`                                       | 2.5 GiB, shared by use           | PostgreSQL (1 GiB of shared buffers; 1.2 GiB resident and 0.6 GiB swapped at the time) and the Sinex daemon (0.4 GiB) | system swap 0.2 to 1.2 GiB over three days; the nightly backup and telemetry reach 9.8 GiB, mostly file cache, and stay unprotected                                                                                      |

The preferred working sets total 14 GiB. `MemoryMin` additionally protects
up to 512 MiB already in use by the session and 128 MiB by the desktop,
with the same 640 MiB allowance on every ancestor. The resident pressure
handler claims 32 MiB within the session. Unused protection leaves RAM
available for builds. Agent slices carry no protection.

With the [multi-generation LRU](https://github.com/gregkh/linux/blob/v7.3.6/mm/vmscan.c#L4784-L4815),
global reclaim can defer a group below its low boundary and then revisit
it. The kernel counts a low event before it tries to evict pages. Use
[`memory.events.local`](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory)
to distinguish a group's events from those of its descendants. Check actual
reclaim, anonymous refaults and full stalls in `memory.stat` and
`memory.pressure` over the same interval. The event count alone cannot
tell how many pages were lost or how long an application waited.

Explicit claims inside a parent that add up to more than the parent's
protection are scaled down together, so an approved exception gets no
protection of its own. To protect one while it runs, raise its parent chain
by its claim at runtime and remove that afterwards. `systemctl set-property`
writes a drop-in named `50-<Property>.conf`, which overrides a value declared
in a unit file (`user-1000.slice`, Home Manager's services) but loses to the
`overrides.conf` drop-ins in which NixOS declares the settings of
`user.slice`, `user@1000.service` and the user slices, because drop-ins apply
in file-name order. A raise therefore goes in a drop-in that sorts after
`overrides.conf`:

```
printf '[Slice]\nMemoryLow=<sum>\n'   | sudo tee /run/systemd/system.control/user.slice.d/zz-<reason>.conf
printf '[Slice]\nMemoryLow=<sum>\n'   | sudo tee /run/systemd/system.control/user-1000.slice.d/zz-<reason>.conf
printf '[Service]\nMemoryLow=<sum>\n' | sudo tee /run/systemd/system.control/user@1000.service.d/zz-<reason>.conf
printf '[Slice]\nMemoryLow=<app + claim>\n' > /run/user/1000/systemd/user.control/app.slice.d/zz-<reason>.conf
systemctl --user set-property --runtime <unit> MemoryLow=<claim>
sudo systemctl daemon-reload; systemctl --user daemon-reload
```

(create a missing `.d` directory first). These files live under `/run` and
end at reboot; a switch does not remove them. Remove them by deleting each
file and running `daemon-reload` in its manager, then compare `memory.low`
in the cgroup files with the declared values. Never use `systemctl revert`:
on NixOS it also deletes the generated drop-ins under `/etc/systemd`.

The Polylogue daemon also carries `MemoryMax=20G`
(`hosts/sinnix-prime/default.nix`). It is not a cap Sinnix wants: the daemon
sizes its engine's memory budget from the limit it finds (three quarters,
15 GiB, half of it the index writer's cache), so this is how it learns its
allowance. A full reindex slows as its random-key indexes outgrow that
cache, so the operator raised it from 12G (a 9 GiB budget). When Polylogue takes
the allowance as a setting, `MemoryMax` goes and that setting carries the
budget.

## Build memory and parallelism

The shared agent tree has no blanket memory or swap ceiling. Finite
AgentCTL jobs get per-unit limits computed from available memory and
successful attempts. Cargo selects its own worker count unless a caller
or project specifies one. Tighter invocation limits still apply. Direct agent shell
commands use the same pressure policy as builds. Their scopes cover argument
expansion before exec, so a runaway shell can be stopped independently
of the agent supervising it. Builds belong in declared operations.

The shared compiler server launches workers in its own unit. Cache misses
are charged there, outside the calling job's limits. The server takes the
same kernel OOM score as a job, and pressure relief considers its entire
cgroup. Stopping it interrupts all in-flight cache clients, including clients
outside the queue. Systemd restarts it. An idle cache with little anonymous
memory is left alone.

## CPU and I/O

`agent.slice` has `CPUWeight=20` against its siblings' default of 100: agent
work runs on idle cores and gets a sixth of contended CPU against one busy
operator slice. Weights compare siblings only, so the Polylogue daemon needs
none of its own; its competition for CPU is agent work, a sibling subtree.
CPU pressure was low when this was set (under 1% stalled for the daemon and
the session), so the weight is insurance against build waves.

The session and applications have a 25 ms `io.latency` target on the
filesystems holding `/nix/store`, `/realm` and `/mnt/nvme-1tb`. This covers
code and profile reads as well as development data. When the kernel detects
a target miss it can delay less protected siblings on that device. These
targets do not guarantee end-to-end application latency.

No I/O weight is enforced. The NVMe drives run without an I/O scheduler and the
SATA drives with `mq-deadline`; neither enforces `io.weight` unless the
`io.cost` controller is enabled on the device. `io.cost` charges reads,
page-cache misses and readahead included, to the cgroup that issues them, but
its automatic model is a generic SSD model of about 466 MiB/s: enabled on the
drive that holds the Polylogue archive, the agent worktrees, scratch and the
Cargo cache, one 768 MiB direct read fell from 663-808 MB/s to 304 MB/s. Weights
also compare siblings only, so PostgreSQL's bulk reads (`system.slice`) compete
with the whole user tree as an equal unless `system.slice` or
`postgresql.service` carries a weight too.

Enabling it is a measured step, run when the drive is quiet:

1. Measure the drive on a scratch file on its filesystem (never the raw
   device): `fio --filename=<mount>/iocost-probe --size=32G --direct=1
--ioengine=libaio --iodepth=64 --runtime=30 --time_based --name=p` with
   `--rw=read --bs=4M` (rbps), `--rw=read --bs=4k` (rseqiops),
   `--rw=randread --bs=4k` (rrandiops) and the same three with `write` and
   `randwrite` (wbps, wseqiops, wrandiops); delete the file afterwards.
2. Load the model and enable the controller (`MAJ:MIN` from
   `/sys/block/<dev>/dev`): `echo "MAJ:MIN ctrl=user model=linear rbps=…
rseqiops=… rrandiops=… wbps=… wseqiops=… wrandiops=…" >
/sys/fs/cgroup/io.cost.model`, then `echo "MAJ:MIN enable=1" >
/sys/fs/cgroup/io.cost.qos`.
3. Keep it only if a direct sequential read is as fast as with the
   controller off (`enable=0` reverts). Then set `IOWeight` on `agent.slice`
   at runtime and time a read through the live Polylogue daemon while an
   agent build reads and writes on the same drive, with and without the
   weight.
4. If the weight shortens the daemon's read, declare the model, the qos line
   and the weights here and in a unit that writes both files at boot.

## Out-of-memory order

The kernel can keep reclaiming pages while applications stall. If an
allocation ultimately triggers an OOM kill, the kernel considers memory
use and the following score adjustments.

| processes                                    | `oom_score_adj` | set by                                                                    |
| -------------------------------------------- | --------------- | ------------------------------------------------------------------------- |
| AgentCTL jobs and compiler cache             | 800             | `agentctl/run.py` and `modules/features/dev/languages.nix`                |
| agent tool commands and MCP servers          | 800             | `scripts/agent-tool-command` before entering the scope                    |
| units agents start with `systemd-run --user` | 800             | `scripts/agent-systemd-run`                                               |
| the devkit test database                     | 800             | `modules/services/devkit-pg.nix`                                          |
| agent CLIs                                   | 500             | the launchers' scope prelude (`modules/features/dev/agents/backends.nix`) |
| everything else in the user manager          | 200             | systemd's default for a user manager                                      |

The scores influence kernel selection. A job carries `OOMPolicy=kill`
so a kernel OOM kills the whole job. A user-requested or pressure-driven
`cgroup.kill` is a signal termination, recorded separately from kernel OOM.

## Per-unit memory bounds

One runaway command must be reclaimed and then killed inside its own cgroup
before it can push the machine into swap. On 2026-12-16 a single tool command
reached 8 GiB and 4.4 GiB of swap in 2.5 minutes and drove the load to 195.
The host renders the protected working sets and two factors from
`flake/data/runtime-defaults.nix`. Reserve 5% of physical RAM and subtract
the protected system and user working sets. Each top-level finite job
reserves the 90th percentile peak of its last 200 measured successes, up
to the budget, so a few small runs cannot hide regular large ones, re-read while it waits so an earlier job's first success counts.
A job without samples reserves what its caller declares (MemoryMax or
MemoryHigh) or 2 GiB, not the budget. Admission compares the demand with
the host itself: MemAvailable less the reserve must hold the demand plus
what admitted jobs may still grow into (their reservations less the current
memory of the reserving pool slices), and memory "some" stall must be under
10%. A job alone is always admitted; if the host cannot be read, the sum of
reservations stays within the budget. A light job passes a waiting heavier
one. Once a waiter is five minutes old its demand is held as room (EASY
backfilling): a later arrival is admitted only if the host could still hold
the waiter beside it once running exclusive measurements end, so passing
never delays the waiter and never stalls behind one that cannot fit yet. Nested jobs borrow the parent admission so a waiting parent cannot
deadlock its child. Kernel locks release reservations and waiting tickets
when a wrapper exits, including after a crash.

The unit receives twice its largest measured peak, up to the budget, as
MemoryMax and MemoryHigh, and
twice the longest successful runtime as RuntimeMaxSec. A timeout since the
most recent success also contributes its measured command duration to that
maximum, without changing the typical runtime or reserved memory. A caller
can always impose a shorter deadline. No job may swap
(MemorySwapMax=0): on 2026-12-21 a check reserving 2 GiB with a 21.6 GiB
bound and 15.6 GiB of swap filled the host's swap. The first run has the
budget as its maximum and no deadline. Only an OOM at the unit bound
retries, once, at twice the limit up to the budget, and not when the bound
already is the budget. Pressure cancellation does not retry.
Older observations use attempt start and receipt publication. New ones
measure the command separately from admission and queueing.

Tool scopes get only MemoryMax (the rendered reserve times the headroom
factor squared) and no swap, so a runaway command is killed in its own scope
instead of being throttled into swap: on 2026-12-20 a shell glob over 250K
entries sat 80 minutes at 86% memory stall under a MemoryHigh bound.
Agent CLIs and service controllers remain independent of finite jobs.

## Automatic and manual recovery

`systemd-oomd` handles severe local stalls in tool and disposable pool
slices (80% memory pressure for 60 seconds). The user service
`sinnix-pressure.service` also watches for desktop distress when build
workers retain memory but show very little pressure themselves.

Once a second it reads the kernel's 10-second full PSI averages. It requires
host memory stalls of at least 10% and either application I/O or application
memory stalls of at least 25%. It checks the same thresholds against
the change in cumulative stall time over the latest sampling interval.
This catches rapid growth without waiting another ten seconds and prevents
a stale average from stopping fresh work. Gaps over five seconds invalidate
the interval. It stops the largest eligible group with
at least 512 MiB of anonymous and shared memory, counting what it has in swap: a runaway already pushed into swap is still the cause of the stalls. If the Nix daemon has at least
that much and exceeds the largest candidate, a disposable job running
`nix build` goes first. The daemon accounts for all its builders together.
Stopping a client withdraws its request and leaves the daemon, other
clients and shared builds alone. The journal records the daemon total
separately from the selected client. Automatic actions are at least
ten seconds apart and require fresh evidence of stalls. A group that was
signalled but has not emptied (pages faulting back from swap, a process in D
state) is reported as dying, not as a failure, and is not chosen again for two
minutes. Read `journalctl --user -u sinnix-pressure` for the measurements and
each stopped group with its size and the command line of its largest process
(secret-named environment values masked).

**F9** requests immediate relief through a file in the user's runtime
directory. The binding also starts `nuke-builds --pending` as a fallback
if the resident handler has not taken the request after 1.5 seconds.
`nuke-builds` by itself requests the same action from a terminal.
It targets active units in disposable pools, direct tools (including stdio
MCP servers), and the busy compiler cache. A first press escalates: it stops
the largest group, measures the stalls for three seconds, and continues with
the next largest only while they go on. It never stops a group under 64 MiB,
such as an agent's running shell command. A second press within 30 seconds
stops every group. Each stop writes the kernel's `cgroup.kill` file and
waits up to two seconds for the group to empty. The notification says how
many groups were stopped and whether a second press would stop more. The agent CLI, service, measurement and
activation pools and backup units are outside the target set.

Both paths hold new disposable AgentCTL commands at admission for 20 seconds.
Shared queues keep their state. The kernel releases the admission lock if
the handler dies. Already admitted work and agents launching new direct
shell commands may still start. The published job definitions determine
which pools are disposable. Test with `agentctl job start sinnix verify_pressure`
in a private delegated cgroup with synthetic pressure and real processes.

## Swap and kernel settings

The kernel is the 7.3 series (`hosts/sinnix-prime/boot.nix`). On a kernel
without `btrfs_inhibit_eb_writeback` (6.18, the default series, and earlier),
sustained memory pressure can force a btrfs filesystem read-only: writeback of
tree blocks a transaction has just copied makes it copy them again until its
space reservation runs out, and the transaction aborts with `-28` although
the filesystem has free space. `grep btrfs_inhibit_eb_writeback /proc/kallsyms`
shows whether the running kernel has the fix.

zram is the only swap, zstd, sized at all of RAM (31 GiB logical).
Its compressed contents consume physical RAM. Compare `zramctl`, host PSI,
per-group anonymous refaults and device reads during load. The kernel's
reclaim, swappiness, watermarks, multi-generation LRU and block schedulers
use their defaults. Scratch lives on disk. `/tmp` is a tmpfs.

Other bounds that hold memory or set priority, each with its own reason at
its declaration: the browser's cache and temporary tmpfs (512 MiB each,
`noswap`; the cache once ran out of inodes), the devkit test database's
`/run/devkit-pg` tmpfs (2 GiB, `noswap`; a disposable `fsync=off` cluster),
PipeWire's realtime priority and `Nice=-11` (audio), the CPU package power
limit (thermal envelope, `modules/profiles/workstation.nix`), and pueued's
descriptor limit.

## Queue

The `measurement` and `activation` groups each run one job at a time.
The `disposable`, `codex` and `service` groups impose no slot limit.
`agentctl pools apply` preserves paused groups and in-flight jobs.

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
remapper must pass letters and F9 on a synthetic keyboard. The probe grabs
the remapped device exclusively so F9 cannot reach the compositor. The remapper itself is never restarted by an activation, and it grabs a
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

## Polylogue live archive activation

Home Manager's `keep-old` policy leaves an existing Polylogue daemon running
through a switch, including while it rebuilds its index. Restart
`polylogue-live.service` explicitly at the chosen cutover. The daemon extends
its start timeout while opening the archive and signals readiness after
its socket answers. The product's 30-second watchdog then monitors the
serving loop. Exit 74 (failed disk sync) and 78 (refused archive) stop
automatic restarts. Other restarts back off to five minutes, and restarting
the daemon leaves hosted sessions running. Sinnix's unit failure hook
handles desktop and phone notices.

Polylogue's Home Manager module installs the native CLI, daemon, browser
host and Zsh completion. The CLI, daemon, browser host and hooks share
`$XDG_CONFIG_HOME/polylogue/polylogue.toml`. The archive runs standalone.
The daemon publishes its MCP link as `%t/polylogue-mcp.sock`. Managed agent
launchers use that link under the user's systemd runtime directory. For
isolated tests, use an explicit `--config` and `--no-sources` or give the
daemon its own `--state-home`. An explicit `--archive` still reads the
caller's XDG configuration. The `polylogue-state` backup covers the previous
databases on the XDG bind mount, which also holds Chrome's registered
unpacked extension.
