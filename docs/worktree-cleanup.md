# Worktree cleanup

`agentctl worktree clean PROJECT --path CHECKOUT` removes the named
registered worktree if its work is published; repeat `--path` for more.
`--all` instead considers every registered non-main worktree of the project.
The command refuses to run with neither.
Locked worktrees and the project's own checkout stay in place.

A checkout is published when its HEAD is in the default branch's history, its
tree equals the current default branch's tree, or a merged pull request has
exactly this HEAD and its merge commit is in the default branch's history.
The command fetches the default branch before these checks. A merged pull
request for an older head does not publish later commits on the same branch.

An unfinished Git operation, tracked changes or untracked files that Git
does not ignore prevent removal.
Ignored files are removed with the checkout. An unfinished queue job whose
working directory is the checkout or one of its subdirectories also prevents
removal; the result names its task ID, job label and state. Agentctl checks the
process paths and open descriptors visible to its user just before removal.
A holder keeps the checkout, and agentctl reports its process ID.
Git keeps checkouts with initialized submodules.

The command saves HEAD under
`refs/agentctl/recovery/checkouts/<path-hash>/<HEAD>`, runs `git worktree remove`,
then removes the checkout's exact Cargo cache directory. It deletes the local
and remote branches only if they still name the published HEAD. A failure
leaves its reason in the command's result. See [the command contract](agentctl.md).

`agentctl worktree clean PROJECT --checkout-only --path CHECKOUT` releases the
named checkout and its exact Cargo cache while keeping its local and remote
branches. Repeat `--path` to select multiple checkouts. Each must be on a named
local branch at the checked commit and free of pending Git operations. The
usual checkout, activity and cache checks apply, and the same recovery ref keeps
HEAD. This mode works with local commits and without a remote or forge.

## Compiler targets

On sinnix-prime, the worktree and scratch roots, Cargo targets and shared compiler cache, and Nix build scratch use dedicated subvolumes on the Kingston SSD. They keep their established paths under `/realm` and `/var/cache/nix-build`. The root backups exclude these workspaces and caches. Git keeps the registered paths of individual checkouts.

The host's `sinnix-cargo-cache.service` checks that `/mnt/nvme-1tb/development/cargo` is provisioned as a Btrfs subvolume before the compiler cache is used. It refuses an existing ordinary path or symlink.

The host selects one writable target per real Git checkout with a root
`Cargo.toml`. Product shells leave `CARGO_TARGET_DIR` alone and call Cargo
directly. A custom inherited path or explicit operation value still wins.
A path in the host's `<cache>/<uid>/<checkout hash>/target` namespace belongs
to the originating checkout. Nested host shells discard it and select again,
even if the first shell only inspected the project.

- `agentctl-devenv` serves both cached `nix-develop` operations and direct
  commands that enter through `dev/shell`. It selects before the shell hook
  runs, inside the job, on each invocation. Pass `cargo …` or `env cargo …`
  directly for command-aware preparation. The host passes Cargo's arguments
  to `sinnix-cargo-target --cargo`. Metadata, inspection, formatting, lockfile
  updates, help, version and explicit `--target-dir` skip preparation. Builds,
  aliases and `xtask` prepare before Cargo takes its locks.
- Simple probes such as `true` and `printenv` use `--select-only`, which writes
  no marker or artifacts. Opaque scripts and interactive shells may build,
  so the host prepares on entry. It does not interpret shell text.
- Direnv prepares after a successful `use flake`. It has no command arguments
  and exports the target for plain Cargo and its children without changing
  the toolchain. Set a custom target before `use flake` to bypass preparation.
  A standalone `nix develop` outside these routes follows Cargo's defaults
  and inherited environment. Re-enter through direnv or `agentctl-devenv`
  when changing checkouts.

Even sequential reuse of a writable target across checkouts is unsafe.
Cargo's relative dep-info paths and source mtimes can make another checkout's
stale path-package build appear current. Dependency-only seeding preserves
independent writable targets.

An empty target is seeded once by reflink. The selector matches checkout
markers against Git's worktrees and prefers siblings with identical Cargo.lock
contents. Within each group it tries the most recently built targets first,
skipping busy or ineligible sources until one supplies dependencies. Once the
target contains artifacts, only Cargo updates them.

Artifact filenames are not content hashes. Builds can produce the same filename
with different metadata and dependency requirements, so independently merging
units can pair a crate with an incompatible dependency build. Seeding takes all
source and destination profile locks together and copies every output before
any fingerprint. Only registry and Git dependencies that both lockfiles pin to
the same checksum or commit, with all their dependencies, qualify. A local
namesake in either checkout excludes the
whole name. This also skips stale units absent from the current lockfiles.
Incremental state, uplifted outputs, test scratch in `target/tmp/` and
`.rustc_info.json` stay local.

Without reflinks or an idle source the target keeps what it has. The selector
writes `CACHEDIR.TAG` because Cargo tags only directories it creates. Each
preparation writes the checkout path to `checkout` beside the target. That
marker's mtime records the last preparation.

A target goes with its checkout. `sinnix-cargo-target --release CHECKOUT`
removes the target of a checkout path that is gone; worktrunk's user
`post-remove` hook runs it for every `wt remove`, and `agentctl worktree clean`
runs it for the checkout it retires. A checkout removed another
way (a bare `git worktree remove`, `rm -rf`) leaves its target until the next
new target is made or the daily expiry runs: both run
`sinnix-cargo-target --release-orphans`, which releases every target whose
marked checkout path is gone.

`--release` and `--release-orphans` keep the target of an existing checkout; a
source directory without `.git` or a dangling symlink still counts as
existing. Unknown or mismatched checkout markers are retained, and a held Cargo
build lock keeps a target. The selector is the one implementation of target
retirement (`--release`, `--release-orphans` and `--evict`). It takes the
entry's lock beside the entry exclusively, so a selection in progress keeps
the target, then holds every Cargo build lock of the target (debug, release
and cross-target profiles) through the rename, so a build that starts later
selects a fresh target; any failed rename or removal exits nonzero. An
interrupted removal leaves the `.evicting.` name, which `--release-orphans` removes
under the same locks, whether or not the checkout still exists.

Interactive shells and direnv leave incrementality to Cargo's selected profile
and explicit caller settings. Projects can set the mode for individual
AgentCTL operations. Workspace manifests own debuginfo settings.

Rustc names each incremental directory after its crate and a hash of the
unit, so a changed `Cargo.lock`, feature set or flag set starts a new
directory and leaves the old one. Cargo names a crate's builds the same way,
and moving the pin of a shared repository renames the builds of every crate
above it. Each preparation of an existing target starts
`sinnix-cargo-target --prune` in the background. In each profile it keeps the
six most recently used incremental directories and the twelve most recent
builds per crate and removes the rest. In a locked checkout, which jobs of many
branches share, it keeps three incremental directories, and if the target is
still larger than 20 GiB, it removes the project's incremental directories and
builds written longest ago until it is not. It leaves builds of registry
crates alone and skips a profile whose build lock is held.

## Build output of idle checkouts

`agentctl worktree build-output` lists every directory under the registered
worktree roots, and every other existing checkout that owns a target in the
compiler cache (a project's main checkout, a checkout made in session
scratch), with the disk use of its build output, when the checkout was last
used and whether it is live. `--root` examines only the named directories.
Build output is the checkout's own entry in the compiler cache above, plus,
for a checkout under a worktree root, these directories directly inside it
when Git ignores them and tracks nothing in them: `target`, `node_modules`,
`.venv`, `dist`, `build`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`.
A checkout reached only through its cache marker offers just the cache entry.
Sizes come from `du`, so blocks shared by reflink between two targets are
counted in each; actual reclaim is typically about half the listed size.

Use `--path CHECKOUT` once per finished checkout to limit both the report
and any expiry to those checkouts. The whole request fails before removal
if a path is outside the selected roots or missing. This lets a worker
release build output while keeping its unpublished branch and checkout.

Last use is the newest of the checkout directory, its Git `HEAD`, index and
reflog, the output directories, and the compiler cache's selection marker and
profile directories. A checkout is live while a process has its working
directory there, an unfinished job runs there, or a build holds its Cargo
target lock. A checkout reached only through its cache marker is judged by
its target alone: its last use comes from the marker and profile directories,
and it is live only while a build holds the target lock or a process has its
working directory or an open file in the target. Shells, editors and landing
controllers that sit in a main checkout for days do not keep an idle target.

`--expire-idle-days N` selects the build output of checkouts that are not live
and were last used at least N days ago. Without `--apply` the selection is
listed; `--apply` removes it. Sources, Git state and the checkout itself are
never touched, and the next build recreates what was removed. Immediately
before removing a checkout's output, `--apply` observes it again and keeps it
if it became live, the checkout path names another directory, or a directory
is no longer ignored, untracked output. Compiler cache entries are retired by
`sinnix-cargo-target --evict CHECKOUT` with the checks above.

A locked checkout (`git worktree lock`; the verification slots are) is in use
between jobs, so its output does not expire by age. Cargo never removes the
builds of earlier dependency versions, so its compiler target goes once the
default branch has dropped or replaced a registry package, or changed a Rust
toolchain file or flake input, since the target was made. A new revision of a
repository that Cargo builds from Git does not count, in either lock. The next target starts empty rather
than from a sibling's builds, and compiles dependencies through sccache.

## Where build output lives and what removes it

On sinnix-prime every checkout's Cargo target is
`/mnt/nvme-1tb/development/cargo/<uid>/<hash>/target`, on the development drive
beside the worktrees, with the shared sccache at
`/mnt/nvme-1tb/development/cargo/<uid>/sccache` (48 GiB limit). A target is 5 to
60 GiB, most of it `incremental/`, which selection prunes as described
above. Four things remove targets:

- `agentctl worktree clean` releases the target of the checkout it retires.
- `wt remove` runs `sinnix-cargo-target --release` for the removed path.
- Making a new target releases every target whose checkout path is gone
  (a bare `git worktree remove` or `rm -rf`).
- The daily user timer `agentctl-worktree-expiry`, below.

`agentctl-worktree-expiry` runs `agentctl worktree clean PROJECT --all
--idle-days 3` for every Git-backed project, so a published worktree unused
for three days is retired with its target and branch. It then runs
`agentctl worktree build-output --expire-idle-days 3 --apply`, which releases
the output of any other checkout unused for as long, and
`sinnix-cargo-target --release-orphans`, which releases targets whose checkout
is gone and finishes interrupted removals. The
recovery ref keeps its HEAD. `--idle-days` uses the same signs of use as
build-output expiry, which keeps a checkout just made from the default branch
(published by definition) until its owner has left it.

`sinnix-observe --format json --section compiler_cache` reports the number
of targets and their total size, and the sccache size. That recursive walk
is a separate request, not part of the storage section or overview.
