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
removal; the result names its task ID, job label and state. Other processes are
neither inspected nor stopped and can lose their working directory.
Git keeps checkouts with initialized submodules.

The command saves HEAD under
`refs/agentctl/recovery/checkouts/<path-hash>/<HEAD>`, runs `git worktree remove`,
then removes the checkout's exact Cargo cache directory. It deletes the local
and remote branches only if they still name the published HEAD. A failure
leaves its reason in the command's result. See [the command contract](agentctl.md).

## Compiler targets

On sinnix-prime, the worktree and scratch roots, Cargo targets and shared compiler cache, and Nix build scratch use dedicated subvolumes on the Kingston SSD. They keep their established paths under `/realm` and `/var/cache/nix-build`. The root backups exclude these workspaces and caches. Git keeps the registered paths of individual checkouts.

The host's `sinnix-cargo-cache.service` checks that `/realm/state/cache/cargo` is provisioned as a Btrfs subvolume before the compiler cache is used. It refuses an existing ordinary path or symlink.

`sinnix-cargo-target` selects a stable target per real checkout path there. Its installed
default and the provisioning unit use the same configured Realm root. Polylogue and
Sinex devshells use it when installed; other hosts retain the ordinary `target/`
fallback. An explicit `CARGO_TARGET_DIR` selects a deliberate distinct target. Direnv
uses the same selection for both projects, and AgentCTL forwards their declared
inherited target through `nix develop --command`. Devkit resolves Cargo's actual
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

Managed sessions and Cargo direnv environments default to `CARGO_INCREMENTAL=0`.
An explicit `CARGO_INCREMENTAL=1` enables incremental rebuilds. Declared AgentCTL operation values
still take precedence over inherited values. Workspace manifests own debuginfo
settings.

## Build output of idle checkouts

`agentctl worktree build-output` lists every directory under the registered
worktree roots (`--root` names others) with the disk use of its build output,
when the checkout was last used and whether it is live. Build output is the
checkout's own entry in the compiler cache above, plus these directories
directly inside the checkout when Git ignores them and tracks nothing in them:
`target`, `node_modules`, `.venv`, `dist`, `build`, `.pytest_cache`,
`.mypy_cache`, `.ruff_cache`. Sizes come from `du`, so blocks shared by
reflink between two targets are counted in each.

Last use is the newest of the checkout directory, its Git `HEAD`, index and
reflog, the output directories, and the compiler cache's selection marker and
profile directories. A checkout is live while a process has its working
directory there, an unfinished job runs there, or a build holds its Cargo
target lock.

`--expire-idle-days N` selects the build output of checkouts that are not live
and were last used at least N days ago, and lists it; `--apply` removes it.
Sources, Git state and the checkout itself are never touched, and the next
build recreates what was removed. A compiler cache entry is renamed under its
build lock before deletion, as `sinnix-cargo-target --release` does.

Names matching `sinnix.services.agentctl.buildOutputExempt` (shell patterns)
are listed as exempt and nothing under them is read, sized or removed. The
list names the checkouts of a campaign whose owner manages their build output;
it is emptied when that campaign ends.
