# Resource control

Agent work can use idle cores. Under contention the host gives interactive
work more CPU weight, protects its working set and limits aggregate agent
memory and swap. The kernel's out-of-memory killer also has an order of
preference. Unlisted settings use kernel and systemd defaults. An operation's descriptor may also give its
job unit `unit_properties` ([agentctl](agentctl.md)). Sinnix's own
declare two: the filesystem index's scan and restore run in 3 GiB without
swap because DuckDB sizes itself from the host otherwise
(`pkgs/sinnix-fs/sinnix_fs/inventory.py`), and `verify_job_limits` checks
the mechanism itself.

## Where things run

In the user manager, every kind of agent work runs below `agent.slice`:
interactive agent CLIs (`agent-cli.slice`), their tool commands and stdio MCP
servers (`agent-tool.slice`), and the agentctl job plane (`agent-ctl.slice`
and its per-pool children, [agentctl](agentctl.md)). Its siblings are the
operator's: `app.slice` (applications, the browser, terminals, the Polylogue
daemon), `session.slice` (compositor, Xwayland, PipeWire), `desktop.slice`
(the desktop shell) and `background.slice`. On the system side, `user.slice`
holds the user manager and `system.slice` the system services, PostgreSQL and
the Sinex daemon among them.

Each agent tool command or stdio MCP server started from an agent CLI runs in
a transient scope under `agent-tool.slice` (`scripts/agent-tool-command`).
Systemd stops the scope and all its processes when the agent's unit ends. The
command keeps its environment, working directory, PID, signals, and terminal.
Short hooks and the status line stay in the agent's unit; commands in queued
jobs stay in the job's unit. Agent CLI version and help queries and Codex's
`app-server proxy` run in the caller's unit.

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

The protection figures total 14 GiB on a 31 GiB machine.
`agent.slice` carries no protection (`flake/tests/agent-tools.nix` checks it).
Use Below to compare each claim with that group's busy working set.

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

## Agent memory ceiling

The whole agent tree shares `MemoryMax=24G` and `MemorySwapMax=3G`. The
operator raised it from 16G so that a Polylogue daemon measured as agent work
gets the same index-writer budget as the live one: under 16G it was capped
at a 12 GiB budget. The bounds below are relations, not separate budgets:
one command's scope is smaller than `agent-tool.slice`, which is smaller
than `agent.slice`, and one job's default is smaller than `agent.slice`
(`checks.runtime-surface-policy`).
A shared `MemoryHigh` also throttles the agent supervising the work. A
single growing shell under the former 13 GiB threshold left the CLI
stalled for most of each minute without reaching the hard limit.

Each direct command and its children run with `MemoryMax=6G` and
`MemorySwapMax=512M` in their own scope (`scripts/agent-tool-command`).
This includes shell expansion before a program starts. All commands and
stdio MCP servers together have `MemoryMax=8G` and `MemorySwapMax=1G`
on `agent-tool.slice`. A single command can exhaust its own allowance
without using the last 2 GiB of the tools' memory budget. Concurrent
commands can still hit the group limit. These limits apply to charged
memory, including file cache. The kernel can reclaim cache before it
needs to kill a process. The outer limit still applies to all groups
combined.

Direct commands have `CPUWeight=50` and `IOWeight=50` on their slice
and default to `CARGO_BUILD_JOBS=4`. Use a declared AgentCTL operation
for heavy builds. Each job unit defaults to `MemoryMax=10G` and
`CARGO_BUILD_JOBS=6` unless its descriptor overrides them. Its pool
controls how many jobs run together.

On 2026-12-14 parallel cargo builds, mostly started from agent shells, held
`agent.slice` at the ceiling for about 5.5 hours: executable pages were
evicted and re-read from the agent drive at up to 1 TB per hour, full memory
pressure stayed above 90% and full I/O pressure above 70%, the desktop froze
on I/O, and the kernel's killer never fired. These settings and the
pressure killer below answer that. A kill there names
`oom_memcg=` ending in `agent.slice` in the kernel log. Global reclaim
can also affect the desktop and services while agent usage is below the
ceiling. When evaluating a change, compare service latency, anonymous
refaults and full stalls during comparable builds with the same measures
at idle. Check the agent subtree's `max` and `oom_kill` counters separately.

## CPU and I/O

`agent.slice` has `CPUWeight=20` against its siblings' default of 100: agent
work runs on idle cores and gets a sixth of contended CPU against one busy
operator slice. Weights compare siblings only, so the Polylogue daemon needs
none of its own; its competition for CPU is agent work, a sibling subtree.
CPU pressure was low when this was set (under 1% stalled for the daemon and
the session), so the weight is insurance against build waves.

The session and the operator's applications (`session.slice`,
`app.slice`) carry an `io.latency` target of 25 ms on the agent drive
(`/mnt/nvme-1tb`, `IODeviceLatencyTargetSec`). `io.latency` needs no I/O
scheduler or cost model: when a protected group misses its target, the
kernel throttles its siblings' I/O on that device, which is `agent.slice`.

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

With no ceiling binding, the kernel's killer acts only when the whole machine
runs out, and it kills the largest process after `oom_score_adj`:

| processes                                    | `oom_score_adj` | set by                                                                    |
| -------------------------------------------- | --------------- | ------------------------------------------------------------------------- |
| agentctl job units                           | 800             | `OOMScoreAdjust` in agentctl's `run.py`                                   |
| agent tool commands and MCP servers          | 800             | `scripts/agent-tool-command` before entering the scope                    |
| units agents start with `systemd-run --user` | 800             | `scripts/agent-systemd-run`                                               |
| the devkit test database                     | 800             | `modules/services/devkit-pg.nix`                                          |
| agent CLIs                                   | 500             | the launchers' scope prelude (`modules/features/dev/agents/backends.nix`) |
| everything else in the user manager          | 200             | systemd's default for a user manager                                      |

Agent work dies first, then agent CLIs, then anything of the operator's. A
job unit carries `OOMPolicy=kill`, so the whole job ends and agentctl reports
it `out-of-memory`; a missing `oom_memcg` in the kernel line means the whole
machine ran out.

The kernel's killer acts only when reclaim fails, and a subtree at its
ceiling can instead thrash for hours. `systemd-oomd` therefore watches
`agent-tool.slice` and the slices of the pools declared `disposable` in
`sinnix.services.agentctl.pools` (`ManagedOOMMemoryPressure=kill`); every
pool has its own `agent-ctl-<pool>.slice` generated from that declaration,
and agentctl reads the same declaration from `/etc/sinnix/agentctl.json`
to place a job. When one has stalled on memory for 80% of
60 seconds, it kills the cgroup below it with the most reclaim, a tool
command's scope or a job's unit. The `codex` (agent CLIs), `measure`,
`service` (landing queues) and `system-build` pools are not disposable, so an
agent run, a measurement, a landing or an activation never dies from its
neighbours' pressure. Long-lived services agents use, the gateway's MCP server and the
devkit database, run in `agent-service.slice`: inside the agent ceiling but
never oomd's candidates. A first setting of 60% over 30 seconds, with an
8 GiB `MemoryHigh` on `agent-tool.slice` that itself raised pressure, killed
the gateway, the devkit database and a measurement within minutes.
Nothing else is watched (`modules/profiles/workstation.nix`), so agent CLIs,
the desktop and services are never its candidates. Its kills appear in
`journalctl -u systemd-oomd`.

## Swap and kernel settings

The kernel is the 7.3 series (`hosts/sinnix-prime/boot.nix`). On a kernel
without `btrfs_inhibit_eb_writeback` (6.18, the default series, and earlier),
sustained memory pressure can force a btrfs filesystem read-only: writeback of
tree blocks a transaction has just copied makes it copy them again until its
space reservation runs out, and the transaction aborts with `-28` although
the filesystem has free space. `grep btrfs_inhibit_eb_writeback /proc/kallsyms`
shows whether the running kernel has the fix.

zram is the only swap, zstd, sized at all of RAM (31 GiB logical; the
module's default is half). It holds the browser's, the daemon's and idle
agent CLIs' cold pages at about a third of their size: 13 GiB in 4.7 GiB of
RAM under agent load. zram never evicts, so agent work cannot push the
operator's cold pages out of it; it can fill it, which costs about 11 GiB of
RAM, charged to no cgroup. With 14 GiB protected and the system's and
kernel's few GiB, agent work then runs short first and the order above picks
the victim. Reclaim, swappiness, watermarks, dirty-page limits, the
multi-generation LRU and the block schedulers are the kernel's defaults.
`/tmp` is a tmpfs of the module's default size (half of RAM); agent and job
scratch lives on disk.

Other bounds that hold memory or set priority, each with its own reason at
its declaration: the browser's cache and temporary tmpfs (512 MiB each,
`noswap`; the cache once ran out of inodes), the devkit test database's
`/run/devkit-pg` tmpfs (2 GiB, `noswap`; a disposable `fsync=off` cluster),
PipeWire's realtime priority and `Nice=-11` (audio), the CPU package power
limit (thermal envelope, `modules/profiles/workstation.nix`), and pueued's
descriptor limit.

## Queue

Pueue groups (`sinnix.services.agentctl.pools`) set how many jobs of a pool
run at once. `measure` runs one job at a time so a measurement has no other
measurement beside it; `system-build` runs one so activations stay ordered.
`compile` and `bulk` run two jobs and `normal` three, so builds cannot
together exhaust agent memory. `codex` (agent CLIs that queue their own
jobs), `service`, `interactive`, the shell pools and `background` run every
ready job: they are light or long-lived, and a supervisor waiting in a slot
must not block the jobs it waits for.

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
