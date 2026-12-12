# Worktree cleanup

`agentctl worktree clean PROJECT` removes registered non-main worktrees whose
work is published. `--path CHECKOUT` limits the command to named checkouts.
Locked worktrees and the project's own checkout stay in place.

A checkout is published when its HEAD is in the default branch's history, its
tree equals the current default branch's tree, or a merged pull request has
exactly this HEAD and its merge commit is in the default branch's history.
The command fetches the default branch before these checks. A merged pull
request for an older head does not publish later commits on the same branch.

Tracked changes and untracked files that Git does not ignore prevent removal.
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

## Compiler targets

On sinnix-prime, the worktree and scratch roots, Cargo targets and shared compiler cache, and Nix build scratch use dedicated subvolumes on the Kingston SSD. They keep their established paths under `/realm` and `/var/cache/nix-build`. The root backups exclude these workspaces and caches. Git keeps the registered paths of individual checkouts.

The host's `sinnix-cargo-cache.service` checks that `/mnt/nvme-1tb/development/cargo` is provisioned as a Btrfs subvolume before the compiler cache is used. It refuses an existing ordinary path or symlink.

`sinnix-cargo-target` selects a stable target per real checkout path there. Its installed
default and the provisioning unit use the same configured Realm root. Polylogue and
Sinex devshells use it when installed; other hosts retain the ordinary `target/`
fallback. Direnv uses the same selection for both projects. AgentCTL leaves a
parent shell's managed `CARGO_TARGET_DIR` behind when entering a project's
Nix shell. The job selects its own checkout's target, even when the caller
already selected it but has yet to seed it. Custom paths and explicit
descriptor overrides keep their usual precedence. Devkit resolves Cargo's actual
target for test/report handling. Durable run history, Sinex service/test state
and independently retained historical binaries keep their current owners.

Writable targets belong to one real checkout. Even sequential reuse of a whole
target across checkouts is unsafe: Cargo's relative dep-info paths and source
mtimes can make another checkout's stale path-package build appear current.
Dependency-only seeding below preserves independent writable targets.

`--select-only` resolves the same checkout target without creating directories,
markers or compiler units. Product shell entry can use it before the requested
command is known. Immediately before invoking Cargo, `--cargo ARGS...` prepares
that target only when the direct arguments may build. Known metadata, project
location, package/tree inspection, version and help commands only select it;
unknown commands, aliases and `xtask` retain normal preparation. An explicit
`CARGO_TARGET_DIR` is returned unchanged, and Cargo's `--target-dir` override
never populates the unused managed target. These modes do not infer commands
from process ancestry. The no-argument selector keeps its existing preparation
behavior for callers that already know they need a build target.

An empty target is seeded once, by reflink, from one idle target: the selector
tries the three most recently built targets of other worktrees and uses the
first idle one. Once the target contains build artifacts, Cargo owns
it: later selections neither add another source's units nor replace its files.

Artifact filenames are not content hashes. Builds can produce the same filename
with different metadata and dependency requirements, so independently merging
units can pair a crate with an incompatible dependency build. Seeding takes all
source and destination profile locks together and copies every output before
any fingerprint. Only registry and Git package units are copied. Path packages
(workspace members and local patches, without `source` in either `Cargo.lock`)
stay local, because another checkout's newer dep-info could otherwise make
outdated code appear current. Incremental state, uplifted outputs, test scratch
in `target/tmp/` and `.rustc_info.json` are not copied.

Without reflinks or an idle source the target keeps what it has. The selector writes the target's
`CACHEDIR.TAG` (Cargo tags only a target directory it creates, and this one
exists first), and on every selection rewrites `checkout` beside the target
with the checkout path. That marker's mtime is the target's last selection.

A target goes with its checkout. `sinnix-cargo-target --release CHECKOUT`
removes the target of a checkout path that is gone; worktrunk's user
`post-remove` hook runs it for every `wt remove`, and `agentctl worktree clean`
removes the target itself as part of its result. A checkout removed another
way (a bare `git worktree remove`, `rm -rf`) leaves its target until the next
new target is made: making one starts `sinnix-cargo-target --release-orphans`
in the background at idle I/O priority, which releases every target whose
marked checkout path is gone.

An existing checkout keeps its target, regardless of idle age or filesystem
use; a source directory without `.git` or a dangling symlink still counts as
existing. Unknown or mismatched checkout markers are retained, and a held Cargo
build lock keeps a target. A released target is renamed under its build lock
before deletion, so a build that starts later selects a fresh target; an
interrupted removal leaves the `.evicting.` name, which meets the same checks.

Interactive shells and direnv leave incrementality to Cargo's selected profile
and explicit caller settings. Projects can set the mode for individual
AgentCTL operations. Workspace manifests own debuginfo settings.

Rustc names each incremental directory after its crate and a hash of the
unit, so a changed `Cargo.lock`, feature set or flag set starts a new
directory and leaves the old one. Each selection of an existing target
starts `sinnix-cargo-target --prune-incremental` in the background, which
keeps the six most recently used incremental directories per crate in each
profile and removes the rest, skipping a profile whose build lock is held.

## Build output of idle checkouts

`agentctl worktree build-output` lists every directory under the registered
worktree roots (`--root` names others) with the disk use of its build output,
when the checkout was last used and whether it is live. Build output is the
checkout's own entry in the compiler cache above, plus these directories
directly inside the checkout when Git ignores them and tracks nothing in them:
`target`, `node_modules`, `.venv`, `dist`, `build`, `.pytest_cache`,
`.mypy_cache`, `.ruff_cache`. Sizes come from `du`, so blocks shared by
reflink between two targets are counted in each.

Use `--path CHECKOUT` once per finished checkout to limit both the report
and any expiry to those checkouts. The whole request fails before removal
if a path is outside the selected roots or missing. This lets a worker
release build output while keeping its unpublished branch and checkout.

Last use is the newest of the checkout directory, its Git `HEAD`, index and
reflog, the output directories, and the compiler cache's selection marker and
profile directories. A checkout is live while a process has its working
directory there, an unfinished job runs there, or a build holds its Cargo
target lock.

`--expire-idle-days N` selects the build output of checkouts that are not live
and were last used at least N days ago. `--min-free-gib N` and
`--max-total-gib N` bound space: while the compiler cache's filesystem has
less than N GiB free, or the listed build output totals more than N GiB by
`du`, the output of further checkouts that are not live is selected, least
recently used first. Without `--apply` the selection is listed, with free
space estimated from `du` sizes; `--apply` removes it and rereads free space
after each checkout. Sources, Git state and the checkout itself are never
touched, and the next build recreates what was removed. A compiler cache
entry is renamed under its build lock before deletion, as
`sinnix-cargo-target --release` does.

## Where build output lives and what removes it

On sinnix-prime every checkout's Cargo target is
`/mnt/nvme-1tb/development/cargo/<uid>/<hash>/target`, on the development drive
beside the worktrees, with the shared sccache at
`/mnt/nvme-1tb/development/cargo/<uid>/sccache` (16 GiB limit). A target is 5 to
60 GiB, most of it `incremental/`, which selection prunes as described
above. Four things remove targets:

- `agentctl worktree clean` removes the target with the checkout it retires.
- `wt remove` runs `sinnix-cargo-target --release` for the removed path.
- Making a new target releases every target whose checkout path is gone
  (a bare `git worktree remove` or `rm -rf`).
- The user timer `agentctl-build-output` runs every 15 minutes with
  `--expire-idle-days 1 --min-free-gib 200 --max-total-gib 500 --apply`, so
  build output of checkouts that are not live stays within one day of use
  and within the space bound, whatever number of worktrees exists.

`sinnix-observe` prints the number of targets and their total size, and
the sccache size, in its storage section.
