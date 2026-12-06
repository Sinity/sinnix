# Resource control

Agent work on sinnix-prime can slow itself down or lose its own jobs; it
cannot take the desktop, the live services or the host with it. Memory is
held to that by protections: the kernel keeps for the desktop and each live
service the memory it needs, and reclaims and kills agent work before them.
Nothing divides the disk between them (see Disk). agentctl starts a job when the memory
the host has free at that moment covers the job's reservation
([memory admission](agentctl.md#memory-admission)); pool widths only say how
many jobs of a kind share the CPU and the disk usefully.

## CPU

The agent slice has a lower CPU weight than the desktop slices. Its work
can use idle cores. The workstation's Intel package power limits apply
independently of CPU scheduling.

## Memory

Every consumer outside agent work has a protection: memory the kernel keeps
for it under reclaim (`MemoryMin`, or `MemoryLow` sized to its measured
working set). A protection costs nothing while its owner does not use it:
the memory is free, admission counts it as free, and jobs may use it. When
the owner grows back into its guarantee, the kernel reclaims unprotected
memory to make room, and agent work is almost all of that. The numbers live
in `hostMemory` and `agentMemory` in `flake/data/runtime-defaults.nix`.

| Protection                          | GiB  | Mechanism                                                                                            |
| ----------------------------------- | ---- | ---------------------------------------------------------------------------------------------------- |
| Physical memory (`MemTotal`)        | 31.2 |                                                                                                      |
| Kernel memory and free-page reserve | 2.0  | uncharged slab, vmalloc and stacks (~1.3), `min_free_kbytes` and watermarks (used, not a protection) |
| Desktop: apps, session, shell       | 6.5  | `MemoryMin` on app (4), session (1.5) and desktop-shell (1)                                          |
| PostgreSQL                          | 2.25 | `MemoryLow`: 1 GiB of shared buffers plus backends and cache                                         |
| sinexd                              | 1.0  | `MemoryLow`                                                                                          |
| NATS, journald capture              | 0.25 | `MemoryLow` 128M each                                                                                |
| Polylogue daemon                    | 1.5  | `MemoryLow`                                                                                          |
| Session producer                    | 0.25 | `MemoryLow`                                                                                          |
| Task-store HTTP servers (on demand) | 0.6  | four `bd serve` units, `MemoryMax` 512M each, stopped after 10 idle minutes                          |
| Other system services               | 1.0  | `MemoryLow` on `system.slice`                                                                        |
| Recovery services                   | 0.25 | `MemoryLow` on `system-critical.slice`                                                               |
| User capture producers              | 0.5  | `MemoryLow` on the user `background.slice`                                                           |
| **The most agent work may hold**    | 14.9 | the job plane's `MemoryMax`                                                                          |

Inside agent work: interactive CLIs (`agent-cli.slice`) keep 3 GiB protected
and have no ceiling; tool commands and MCP servers (`agent-tool.slice`) stop
at 5. The job plane (`agent-ctl.slice`) stops at what the protections leave,
14.9 GiB. That ceiling is a backstop, not the admission limit: it ends one
job that outgrows its reservation before the plane alone can push the
desktop or a service under its guarantee. A pool slice sets its own limit
only where it is tighter than the plane's.

The zram store has no line. Its RAM comes from the pages it holds; a full
store (about 4.75 GiB at the measured 3.3:1) is paid for like any other
overrun, by reclaiming and then killing agent work.

### When the desktop grows while jobs run

Jobs are admitted into free memory, which includes the unused part of every
guarantee. When the desktop or a service then grows:

1. The kernel reclaims unprotected memory first: page cache everywhere, then
   the anonymous memory of agent work, which it compresses into zram (jobs
   may swap 2 GiB in all, tools 2 GiB, the CLIs without limit). The jobs
   slow down; the desktop does not, because what it holds below its
   `MemoryMin` is never reclaimed and services below their `MemoryLow` are
   reclaimed only when nothing unprotected is left.
2. If the whole machine then stalls on memory with little available,
   memory-stall-killer ends the newest job, tool command or build, whole
   (see below).
3. If memory still runs out, the kernel kills by OOM score: job units first
   (900), then rebuilds, tool commands, the CLIs; the desktop and services
   rank below all of them (see below).

Admission stops starting new jobs as soon as free memory falls, so this
happens only to jobs already running. Step 1 needs room in swap: when zram
is nearly full (past 90%), admission also keeps free memory above 10% of
`MemTotal`, so that the desktop's growth does not carry the host straight
into step 2 or 3.

An agent's tool commands and MCP servers share one unit,
`agent-tool-<agent unit>.service`, which `agent-tool-command` starts with the
agent's first command and which stops when the agent's own unit does. Each
command runs in its own leaf cgroup of that unit (`cmd-<pid>`) with the memory
controller enabled, so the kernel and memory-stall-killer act on one command;
the unit's own process removes the leaves of finished commands. A unit per
command would be a journal line per command, with no end recorded for a scope.
A helper launch of an agent CLI that is not a session (a version or help
query, Codex's `app-server proxy`) stays where it was started and gets no
unit.

Each live service also has a ceiling that ends a leak inside its own unit:

| Unit                   | `MemoryHigh` | `MemoryMax` | `MemorySwapMax` | Two-week peak             |
| ---------------------- | ------------ | ----------- | --------------- | ------------------------- |
| PostgreSQL             | 8G           | 9G          | -               | 8.1G (at its high)        |
| sinexd                 | -            | 8G          | 2G              | 6.0G resident, 2G swapped |
| NATS                   | 1G           | 1.5G        | -               | 0.7G                      |
| journald capture       | 1G           | 2G          | -               | 2G, page cache            |
| Polylogue daemon       | -            | 8G          | 1G              | 5.3G resident             |
| User capture producers | -            | 3G          | -               | 0.3G                      |

The Polylogue daemon, its index build included, must fit 8 GiB resident and
1 GiB swapped; beyond that the kernel kills it inside its own unit.

PostgreSQL keeps 1 GiB of shared buffers in ordinary shared memory, charged to
`postgresql.service`; its 8G high and 9G max cover the buffers, backends and
the cluster's page cache. The rest of the 380 GB cluster is read through the
kernel's page cache. The pool is too small if, at steady state, the buffer hit
ratio in `pg_stat_database` (`blks_hit / (blks_hit + blks_read)`) falls well
below 99% while `pg_buffercache` shows most buffers at usage count 4-5 and the
unit's `workingset_refault_file` climbs.

The PostgreSQL maintenance database exposes `pg_stat_statements` for the
Sinex cluster. Compare statement read blocks and read time over one window
with the unit's physical device reads. PostgreSQL buffer misses also count
reads supplied by the kernel page cache. Use `pg_stat_io` to distinguish
client work from workers such as autovacuum.

The cgroup filesystem is mounted with `memory_recursiveprot`: protection a
consumer does not use passes to its siblings. The user slice's `MemoryLow`
therefore equals the sum of the protections below it (desktop, user live
services, capture producers), so agent work, the other child of the user
manager, inherits only the part of those currently unused.

Memory no protection covers (the desktop above its guarantee, a service
between its protection and its ceiling, rebuild evaluations in the user
`nix-build.slice`, 10G high and 12G max, the Nix daemon's builders, and
backups) competes with agent work under reclaim, and agent work is the
largest unprotected consumer.

The Nix daemon's builders run in the system `nix-build.slice`, outside the
unit of the job or rebuild that asked for them, so admission neither sees
their memory in advance nor charges it to that job. Their slice stops at
6 GiB with no swap: there the kernel ends the largest builder, the daemon
keeps running and that build fails as out of memory. On 30 November two
four-core C++ builds grew from 0.2 to 9.9 GiB in 32 s, with the host at
10 GiB available and the slice's ceiling then at 12G; the host ran out and
the emergency killer then in use took four processes, two of them
bystanders. Over the two days
before, builders held at most 0.9 GiB.

### What is killed

At a ceiling (the job plane, the tool slice) the kernel first
reclaims and swaps inside it, which slows the work down, and then kills
inside it at once. No agent slice has a `MemoryHigh`: a `MemoryHigh` below a
ceiling throttles without ever killing. On the job and tool slices it held
runaway allocators throttled for minutes; on the CLI slice, with its swap full,
it held every session asleep while the kernel evicted and re-read the CLIs'
own code, until the host was rebooted. At a ceiling the kernel chooses by OOM
score, and the scores rank the kinds of agent work (they also rank them for
the kernel's killer when the whole machine runs out):

1. agentctl job units, `OOMScoreAdjust=900` (measurement jobs 100). A job unit
   carries `OOMPolicy=kill`, so the whole job ends, and agentctl reports it as
   `out-of-memory` with `killed: out of memory` in its
   log. Borg drains rank with them at 900 and resume on their next run.
2. Rebuilds (their `nix-build.slice` unit) and the Nix daemon's builders, 850.
3. Tool commands, 800 (`agent-tool-command`).
4. The agent CLIs themselves, 300.

The kernel adds to each rank the process's share of RAM (about 78 points for
2.5 GiB), and kills the highest total. Rebuilds sit below agentctl jobs because
activation is how the host's own fixes land: at an equal rank a rebuild's
2.5 GiB evaluation was the largest process and died to agent compiles four
times in a row (2026-11-24). They sit above tool commands so that a host OOM
during a large build does not kill tiny tool commands first, freeing nothing.

Compare (`sinnix rank desktop`) runs in its own scope in `app.slice`, so its
memory counts on the apps line whatever launched it, with `MemoryHigh=3G`
and `MemoryMax=4G`. Compare decodes with `nvdec`, which keeps frames on the
GPU; each playing 8K video still costs about 640 MiB resident for its CUDA
context and decoder (half NVIDIA driver mappings, half heap), so two
playing measure 1.7 GiB and frames alone 0.4 GiB. Closing a player returns
that memory; its launcher sets `MALLOC_ARENA_MAX=2` so glibc does not keep
an arena per finished decoder thread.

When the whole machine stalls for want of memory, `memory-stall-killer`
(`modules/services/memory-stall-killer.nix`, one C file in
`pkgs/memory-stall-killer/`) ends the newest unit of agent work. It fires on
three conditions:

- Thrash, the shape of this host's freezes: swap nearly full, so reclaim
  drops file pages, which are read straight back from disk. Memory pressure
  stays at 1-12% and `MemAvailable` stays high (file cache counts as
  available); what shows is the file working-set refault rate
  (`workingset_refault_file`), I/O pressure and tasks blocked in
  uninterruptible sleep. Over below's per-second record of November no one
  figure separates the freezes from healthy heavy days, so it acts only on
  the conjunction, judged over each 60 s: refaults at least 40,000 pages/s,
  every task stalled on I/O at least 60% of the time, free swap never above
  25% and at least 20 tasks blocked on average, held for 7 min on end. That
  held for 11.7-59 min in each freeze and at most 4.2 min on any other day
  of the month.
- A fast memory stall: every non-idle task stalled on memory for 300 ms
  within 2 s (a pressure-stall trigger on `/proc/pressure/memory`) while at
  most 10% of RAM is available. A group throttled at its own ceiling, or
  the only work on an idle machine, stalls just as fully with memory to
  spare, which the availability gate tells apart.
- A floor: at most 3% of RAM available, whatever the cause. The kernel's
  own killer is then seconds away, and it would choose by score.

It kills the newest leaf cgroup holding at least 256 MiB of anonymous memory
plus swap among the job pools (not pueued's slice, not measurements), the
tool commands' leaves and the Nix builds (each in its own cgroup under
`nix-daemon.service`, `use-cgroups`), all at once through
`cgroup.kill`, and chooses nothing else until that cgroup is empty and 3 s
have passed. The newest work is what tipped the machine over and has the
least done. It marks the cgroup as systemd-oomd did, so a job unit ends
`Result=oom-kill` and agentctl reports it `out-of-memory`; a tool command
dies with SIGKILL (exit 137). Each kill is one journal line naming the
cgroup, its memory and swap, its age, its process count and the figures
that fired it and the rule that chose the victim.

When no agent work qualifies, the shortage has another cause (a browser, a
service, a runaway desktop program), and the victim is the largest leaf
cgroup anywhere by the same measure, outside a short protected list that
the module declares with a reason for each entry: PID 1, systemd's own
services and the system bus, the logins (greetd, the consoles, the login
session, the user manager), the services needed to observe or regain
control (this program, sshd, the keyboard remapper, below, telemetry), the
live record and the capture producers (killed mid-write they lose data),
the compositor and session services, the desktop shell,
and the terminals. The browser is not protected: outside agent work it is
the usual culprit, and ending its unit is what a person would do. The
interactive agent sessions are never chosen as agent work, but they can be
the largest group outside it.

systemd-oomd is off. Its pressure rule reads the monitored group's own
`memory.pressure` "full" ten-second average and its swap rule reads swap
fullness, so it was blind to the thrash (memory pressure 1-12%; on 15
November it considered agent groups 751 times in ten minutes and killed
nothing) and killed healthy work: Nix evaluation throttled at a 3 GiB
`MemoryHigh` with memory to spare (June), lanes in their verification phase
at 10%/5 s (August), an ordinary build and a check with 6.6 GiB available at
an 80% swap line (November). In the VM check at 10%/2 s it killed a job
brushing its `MemoryHigh` about 5 s after it started, with 1.9 of 3 GiB
available, and never acted on a job growing past the machine's memory.

The same scores apply if the kernel's own killer has to act (the thrash
guard `lru_gen/min_ttl_ms` 1000, or a true out-of-memory): job units and
tool commands rank above Chrome's renderers (200-300) and everything else.
The thrash guard acts only from kswapd, never in a group's own reclaim at
its ceiling, and only when every group's oldest evictable generation is
younger than a second; a refault cycle through 1-5 GiB of cache at
80-500 MB/s takes 2-60 s, so the thrash above does not reach it.
Nothing else in user space kills for memory: earlyoom and systemd-oomd are
gone.

### Swap

zram is the only swap. The 16 GiB device holds about 4.75 GiB of RAM at the
measured 3.3:1 ratio. Swapping to it is far
cheaper than re-reading files, so `vm.swappiness` is 170: the kernel compresses
cold anonymous memory before it drops page cache. The device size is the only
bound. A resident limit below it would make swap writes fail while swap still
reads as free, so the kernel would keep reclaiming and no swap-based kill rule
would fire. The tool slice and the job plane
may each swap 2 GiB, sinexd 2 GiB, the Polylogue daemon 1 GiB; interactive
sessions are not limited, so idle ones compress into zram.

## Disk

No controller divides disk time between slices: the kernel's I/O cost
controller is off on every device, and the block schedulers in use
(`mq-deadline` on the NVMe, set by a udev rule, and on the SATA drives) do not
honour `IOWeight`, so no unit sets one. What still shapes I/O:

- `IOSchedulingClass=idle` on units that yield the disk for themselves (the
  hourly Borg custody jobs, the previous-boot `/realm/tmp` sweep) and
  `ionice -c 3` in the tmp sweep and the Cargo target pruner: `mq-deadline`
  dispatches the idle class only when no other class has requests queued.
  Priority levels within a class have no effect.
- `IOReadBandwidthMax`/`IOWriteBandwidthMax`, which the block throttle
  enforces regardless of scheduler: the ChatGPT app's state writes are capped
  at 30 MB/s, and an agentctl operation may declare a cap in
  `unit_properties`.
- The NVMe's own dirty-page budget (`hosts/sinnix-prime/storage.nix`).

| Device                   | Holds                                   | Scheduler   |
| ------------------------ | --------------------------------------- | ----------- |
| NVMe (Crucial P3, QLC)   | `/realm`: worktrees, builds, PostgreSQL | mq-deadline |
| SATA SSD (Crucial MX500) | `/`, `/nix/store`, `/home`              | mq-deadline |

The QLC NVMe sustains about 25-50 MB/s of writes once its SLC cache is spent.
A write-heavy agent job beside PostgreSQL shares that rate. With the cost
controller on and a hand-set model, the NVMe ran a sequential agent write at
6 MB/s (945 ms mean latency) against 18 MB/s (387 ms) with it off, and 4 KiB
random writes at 791 against 1,119 per second (2026-11-30, other work
running).

### Full-volume backup admission and live archive activation

The Realm, Persist and genome drains share the existing borgdrain.slice
(6 GiB resident in total, no swap). Before starting, each waits for at least
8 GiB available RAM. If the Polylogue user manager is active, Polylogue
must report that it has caught up as well as installed a current index.
That leaves the resource-intensive catch-up after a rebuild to finish before
the drain starts. Waiting takes no Borg lock. Local snapshot acquisition
and the hourly custody jobs remain independent.

The systemd admission timer checks only running full-volume drains. If a
live rebuild starts after admission, or memory crosses the emergency
watermark, it requeues the affected drain through the same admission wait;
the unacknowledged snapshot and any Borg checkpoint remain recoverable.
The upper start watermark and lower emergency watermark avoid oscillation.
This is a sampled guard, not a host-wide atomic memory reservation.

Home Manager uses sd-switch's keep-old policy for Polylogue: switching
the workstation installs the unit configuration but never restarts its
existing process. For an intentional product or archive upgrade, verify
the live status, prepare the new archive and explicitly restart
polylogue-live.service only at the chosen cutover. Do not treat successful
activation alone as evidence of a running daemon upgrade. The service keeps
normal automatic recovery after an unexpected exit.
