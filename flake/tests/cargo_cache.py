"""Run cache provisioning and selection with synthetic Git checkouts and Btrfs."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PROVISION, SELECTOR, DIRENV = map(Path, sys.argv[1:4])
del sys.argv[1:4]


class CargoCache(unittest.TestCase):
    def wait_for_detached(self):
        needle = str(self.root).encode()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            running = False
            for proc in Path("/proc").iterdir():
                if not proc.name.isdigit() or int(proc.name) == os.getpid():
                    continue
                try:
                    if any(
                        needle in (proc / name).read_bytes()
                        for name in ("cmdline", "environ")
                    ):
                        running = True
                        break
                except OSError:
                    continue
            if not running:
                return
            time.sleep(0.05)

    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        # The selector detaches orphan release and incremental pruning; they
        # still write locks under the cache, so removal waits for them.
        self.addCleanup(self.wait_for_detached)
        self.cache = self.root / "cache"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "btrfs").write_text(
            f"#!{shutil.which('bash')}\nset -eu\n"
            'if [ "$2" = show ]; then test "${DENY_TREE_SEARCH:-0}" != 1; test -f "$3/.subvolume"; '
            'elif [ "$2" = create ]; then mkdir "$3"; touch "$3/.subvolume"; '
            "else exit 9; fi\n"
        )
        (self.bin / "stat").write_text(
            f"#!{shutil.which('bash')}\nset -eu\n"
            'if [ "$1" = -f ] && [ "$3" = %T ]; then '
            'printf "%s\\n" "${FIXTURE_FILESYSTEM:-btrfs}"; '
            'elif [ "$1" = -c ] && [ "$2" = %i ] && [ -f "$3/.subvolume" ]; then '
            'printf "%s\\n" "${FIXTURE_INODE:-256}"; '
            f'else exec "{shutil.which("stat")}" "$@"; fi\n'
        )
        # Provisioning may change only the new cache root, never its contents.
        (self.bin / "chown").write_text(f"#!{shutil.which('bash')}\nexit 0\n")
        (self.bin / "sinnix-cargo-target").write_text(
            f'#!{shutil.which("bash")}\nexec bash "{SELECTOR}" "$@"\n'
        )
        for p in self.bin.iterdir():
            p.chmod(0o755)
        self.env = dict(
            os.environ,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            CARGO_HOME=str(self.root / "cargo-home"),
            CARGO_BUILD_JOBS="1",
            RUSTC_WRAPPER="",
            XDG_CACHE_HOME=str(self.root / "xdg-cache"),
            PATH=f"{self.bin}:{os.environ['PATH']}",
            CARGO_CACHE_ROOT=str(self.cache),
            CARGO_CACHE_USER="fixture",
            SINNIX_CARGO_CACHE_ROOT=str(self.cache),
        )
        self.env.pop("CARGO_TARGET_DIR", None)
        self.env.pop("CARGO_INCREMENTAL", None)
        self.direnv = self.root / "direnvrc"
        self.direnv.write_text(DIRENV.read_text())
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        subprocess.run(
            ["git", "init", "-q", str(self.checkout)], env=self.env, check=True
        )

    def run_bash(self, script, *, env=None, check=True):
        return subprocess.run(
            ["bash", "-c", script],
            cwd=self.checkout,
            env=env or self.env,
            text=True,
            capture_output=True,
            check=check,
        )

    def provision(self, *, check=True):
        return self.run_bash(f'bash "{PROVISION}"', check=check)

    def select(self, *args, env=None, check=True):
        return subprocess.run(
            ["bash", str(SELECTOR), *args],
            cwd=self.checkout,
            env=env or self.env,
            text=True,
            capture_output=True,
            check=check,
        )

    def test_provisioning_is_repeatable_and_refuses_existing_ordinary_paths(self):
        self.cache.mkdir()
        value = self.cache / "retained"
        value.write_bytes(b"must survive")
        self.assertNotEqual(self.provision(check=False).returncode, 0)
        self.assertEqual(value.read_bytes(), b"must survive")
        self.assertFalse((self.cache / ".subvolume").exists())
        value.unlink()
        self.cache.rmdir()
        self.provision()
        self.provision()
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)

    def test_symlink_root_is_refused_by_both_owners(self):
        other = self.root / "other"
        other.mkdir()
        (other / ".subvolume").touch()
        self.cache.symlink_to(other, target_is_directory=True)
        self.assertNotEqual(self.provision(check=False).returncode, 0)
        self.assertNotEqual(self.select(check=False).returncode, 0)
        self.assertEqual(list(other.iterdir()), [other / ".subvolume"])

    def test_unprovisioned_cache_is_not_created_by_the_selector(self):
        self.assertNotEqual(self.select(check=False).returncode, 0)
        self.assertFalse(self.cache.exists())

    def test_checkouts_are_isolated_and_explicit_targets_take_precedence(self):
        self.provision()
        first = Path(self.select().stdout.strip())
        self.assertTrue(first.is_dir())
        # Worktree cleanup retires only a tagged target.
        self.assertTrue(
            (first / "CACHEDIR.TAG")
            .read_text()
            .startswith("Signature: 8a477f597d28d172789f06886806bc55\n")
        )
        self.assertTrue(first.is_relative_to(self.cache))
        self.assertEqual(self.select().stdout.strip(), str(first))
        second = self.root / "second"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.checkout),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "fixture",
                "--allow-empty",
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.checkout),
                "worktree",
                "add",
                "-q",
                "--detach",
                str(second),
            ],
            check=True,
        )
        output = subprocess.check_output(
            ["bash", str(SELECTOR)], cwd=second, env=self.env, text=True
        ).strip()
        self.assertNotEqual(output, str(first))
        explicit = dict(self.env, CARGO_TARGET_DIR=str(self.root / "leased"))
        self.assertEqual(
            self.select(env=explicit).stdout.strip(), explicit["CARGO_TARGET_DIR"]
        )
        self.assertFalse(Path(explicit["CARGO_TARGET_DIR"]).exists())

    def test_explicit_target_is_not_prepared_by_any_command_mode(self):
        explicit = dict(self.env, CARGO_TARGET_DIR=str(self.root / "explicit"))
        for args in [
            [],
            ["--select-only"],
            ["--cargo", "build"],
            ["--cargo", "metadata"],
        ]:
            with self.subTest(args=args):
                self.assertEqual(
                    self.select(*args, env=explicit).stdout.strip(),
                    explicit["CARGO_TARGET_DIR"],
                )
                self.assertFalse(self.cache.exists())
                self.assertFalse(Path(explicit["CARGO_TARGET_DIR"]).exists())

    LOCK = (
        "[[package]]\n"
        'name = "dep"\n'
        'version = "1.0.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        "\n"
        "[[package]]\n"
        'name = "member"\n'
        'version = "0.1.0"\n'
    )

    def lanes(self):
        """A repository whose worktrees select targets; returns helpers."""
        self.provision()
        # The sandbox filesystem has no reflinks; the copy itself is what
        # matters here.
        (self.bin / "cp").write_text(
            f'#!{shutil.which("bash")}\nargs=()\nfor a in "$@"; do '
            '[ "$a" = --reflink=always ] || args+=("$a"); done\n'
            f'exec "{shutil.which("cp")}" "${{args[@]}}"\n'
        )
        (self.bin / "cp").chmod(0o755)
        git = [
            "git",
            "-C",
            str(self.checkout),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
        ]
        if not (self.checkout / "Cargo.lock").exists():
            (self.checkout / "Cargo.lock").write_text(self.LOCK)
            (self.checkout / "Cargo.toml").touch()
        (self.checkout / "flake.nix").write_text("{ }\n")
        subprocess.run([*git, "add", "."], env=self.env, check=True)
        subprocess.run([*git, "commit", "-qm", "fixture"], env=self.env, check=True)

        def worktree(name):
            path = self.root / name
            subprocess.run(
                [*git, "worktree", "add", "-q", "--detach", str(path)],
                env=self.env,
                check=True,
            )
            return path

        def select_in(path, *args, **extra):
            result = subprocess.run(
                ["timeout", "10s", "bash", str(SELECTOR), *args],
                cwd=path,
                env=dict(self.env, **extra),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return Path(result.stdout.strip())

        return worktree, select_in

    @staticmethod
    def build_unit(target, unit, *, profile="debug", content=b"compiled"):
        """Write one Cargo unit's outputs, as a build does, and return them."""
        name, digest = unit.rsplit("-", 1)
        crate = name.replace("-", "_")
        root = target / profile
        (root / ".fingerprint" / unit).mkdir(parents=True, exist_ok=True)
        (root / ".fingerprint" / unit / f"lib-{crate}").write_text(digest)
        (root / "deps").mkdir(exist_ok=True)
        outputs = [
            root / "deps" / f"lib{crate}-{digest}.rlib",
            root / "deps" / f"lib{crate}-{digest}.rmeta",
            root / "deps" / f"{crate}-{digest}.d",
            root / "deps" / f"{crate}-{digest}.{crate}.0.rcgu.o",
        ]
        for output in outputs:
            output.write_bytes(content)
        os.utime(root / ".fingerprint", None)
        return [p.relative_to(target) for p in outputs]

    def enter(self, checkout, *argv, **extra):
        """Real AgentCTL entry, including its shell hook, with Nix stubbed."""
        nix = self.bin / "nix"
        nix.write_text(
            f"#!{shutil.which('bash')}\n"
            'if [ "$1" = --version ]; then echo fixture; exit; fi\n'
            'test "$1" = print-dev-env || exit 1\n'
            'case " $* " in *" --no-update-lock-file "*) ;; *) exit 1 ;; esac\n'
            'while [ "$#" -gt 1 ] && [ "$1" != --profile ]; do shift; done\n'
            'test "$1" = --profile && ln -s "$0" "$2" || exit 1\n'
            "echo 'export HOOK_TARGET=\"$CARGO_TARGET_DIR\"'\n"
        )
        nix.chmod(0o755)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentctl.devenv",
                "--input=flake.nix",
                "--input=Cargo.toml",
                "--",
                *argv,
            ],
            cwd=checkout,
            env=dict(self.env, **extra),
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_cargo_reuses_git_dependency_and_rebuilds_only_the_checkout(self):
        # Cargo itself judges freshness. No registry, remote or product inputs.
        dep = self.root / "dep"
        for path in (self.checkout, dep):
            (path / "src").mkdir(parents=True)
            (path / "Cargo.toml").write_text(
                f'[package]\nname = "{path.name}"\nversion = "0.1.0"\nedition = "2021"\n'
            )
        (dep / "src/lib.rs").write_text("pub fn value() -> usize { 42 }")
        git = [
            "git",
            "-C",
            str(dep),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=f@example.invalid",
        ]
        for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "dependency"]):
            subprocess.run([*git, *args], env=self.env, check=True)
        with (self.checkout / "Cargo.toml").open("a") as manifest:
            manifest.write(f'[dependencies]\ndep = {{ git = "{dep.as_uri()}" }}\n')
        (self.checkout / "src/lib.rs").write_text("pub use dep::value;")
        self.run_bash("cargo generate-lockfile")
        worktree, select_in = self.lanes()
        # Use real reflinks on Btrfs and the fixture copy in the Nix sandbox.
        if (
            subprocess.check_output(
                ["stat", "-f", "-c", "%T", self.root], text=True
            ).strip()
            == "btrfs"
        ):
            (self.bin / "cp").unlink()

        def build(path, *prefix, **env):
            start = time.monotonic()
            output = self.enter(
                path,
                *prefix,
                "cargo",
                "build",
                "--frozen",
                "--message-format=json",
                **env,
            )
            freshness = {
                message["target"]["name"]: message["fresh"]
                for message in map(json.loads, output.splitlines())
                if message["reason"] == "compiler-artifact"
            }
            print(
                f"Cargo {path.name} {freshness} in {time.monotonic() - start:.3f}s",
                file=sys.stderr,
            )
            return freshness

        self.assertEqual(build(self.checkout), {"dep": False, "checkout": False})
        warm = select_in(self.checkout, "--select-only")
        lane = worktree("second checkout")
        target = select_in(lane, "--select-only")
        parent = {"CARGO_TARGET_DIR": str(warm)}
        metadata = self.enter(
            lane,
            "env",
            "cargo",
            "metadata",
            "--no-deps",
            "--format-version=1",
            **parent,
        )
        self.assertEqual(json.loads(metadata)["target_directory"], str(target))
        self.assertFalse(target.exists())
        self.assertEqual(build(lane, "env", **parent), {"dep": True, "checkout": False})
        self.assertEqual(build(lane), {"dep": True, "checkout": True})
        (lane / "src/lib.rs").write_text(
            "pub fn changed() -> usize { dep::value() + 1 }"
        )
        self.assertEqual(build(lane), {"dep": True, "checkout": False})
        self.assertEqual(build(self.checkout), {"dep": True, "checkout": True})
        self.assertNotEqual(warm, target)
        library = next((target / "debug/deps").glob("libdep-*.rlib"))
        self.assertFalse(library.samefile(warm / library.relative_to(target)))
        self.assertEqual((target.parent / "checkout").read_text(), f"{lane}\n")

    def test_cargo_builds_a_moved_dependency_and_its_dependents_again(self):
        # Cargo itself judges what a seed from before the move is worth.
        git = ["git", "-c", "user.name=Fixture", "-c", "user.email=f@example.invalid"]

        def crate(path, code, *dependencies):
            (path / "src").mkdir(parents=True, exist_ok=True)
            (path / "src/lib.rs").write_text(code)
            needs = "".join(
                f'{name} = {{ git = "{(self.root / name).as_uri()}" }}\n'
                for name in dependencies
            )
            (path / "Cargo.toml").write_text(
                f'[package]\nname = "{path.name}"\nversion = "0.1.0"\n'
                f'edition = "2021"\n[dependencies]\n{needs}'
            )

        def publish(name, code, *dependencies):
            path = self.root / name
            crate(path, code, *dependencies)
            for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "version"]):
                subprocess.run([*git, "-C", path, *args], env=self.env, check=True)

        def build(target, value):
            # The compiler evaluates the dependencies. Nothing is linked.
            (self.checkout / "src/lib.rs").write_text(
                f"const _: () = assert!(upper::value() + apart::value() == {value});\n"
            )
            output = subprocess.check_output(
                ["cargo", "build", "--frozen", "--message-format=json"],
                cwd=self.checkout,
                env=dict(self.env, CARGO_TARGET_DIR=str(target)),
                text=True,
            )
            messages = [json.loads(line) for line in output.splitlines()]
            return {
                message["target"]["name"]: message["fresh"]
                for message in messages
                if message["reason"] == "compiler-artifact"
            }

        def seed(source, name, *lock):
            target = self.root / name
            target.mkdir()
            subprocess.run(
                ["bash", SELECTOR, "--seed-dependencies", source, target, *lock],
                cwd=self.checkout,
                env=self.env,
                check=True,
            )
            return target

        publish("lower", "pub const fn value() -> usize { 1 }")
        publish(
            "upper", "pub const fn value() -> usize { lower::value() * 10 }", "lower"
        )
        publish("apart", "pub const fn value() -> usize { 5 }")
        crate(self.checkout, "", "upper", "apart")
        manifest = self.checkout / "Cargo.toml"
        manifest.write_text(manifest.read_text().replace('"checkout"', '"app"'))
        self.run_bash("cargo generate-lockfile")
        self.lanes()
        first = self.root / "first"
        names = ("lower", "upper", "apart", "app")
        self.assertEqual(build(first, 15), dict.fromkeys(names, False))
        saved = seed(first, "saved")
        lock = self.root / "saved.lock"
        shutil.copyfile(self.checkout / "Cargo.lock", lock)

        warm = dict(dict.fromkeys(names, True), app=False)
        self.assertEqual(build(seed(saved, "unmoved", lock), 15), warm)
        publish("lower", "pub const fn value() -> usize { 2 }")
        self.run_bash("cargo update --package lower")
        moved = dict(dict.fromkeys(names, False), apart=True)
        self.assertEqual(build(seed(saved, "moved", lock), 25), moved)
        # Cargo reaches the same verdict when it is given the older units, too.
        everything = self.root / "everything"
        shutil.copytree(saved, everything)
        self.assertEqual(build(everything, 25), moved)

    def test_shell_selection_and_cargo_introspection_do_not_populate_targets(self):
        worktree, select_in = self.lanes()
        seed = select_in(worktree("warm"))
        dep = "dep-0123456789abcdef"
        outputs = self.build_unit(seed, dep)
        requests = [
            ["--select-only"],
            ["--cargo"],
            [
                "--cargo",
                "metadata",
                "--locked",
                "--offline",
                "--no-deps",
                "--format-version",
                "1",
            ],
            ["--cargo", "+stable", "--offline", "--color", "never", "metadata"],
            ["--cargo", "locate-project"],
            ["--cargo", "pkgid"],
            ["--cargo", "tree"],
            ["--cargo", "read-manifest"],
            ["--cargo", "verify-project"],
            ["--cargo", "--version"],
            ["--cargo", "build", "--help"],
            ["--cargo", "fmt", "--all"],
            ["--cargo", "update", "-p", "dep"],
            ["--cargo", "nextest", "--version"],
            ["--cargo", "nextest", "--help"],
            ["--cargo", "help", "xtask"],
            ["--cargo", "--list"],
            ["--cargo", "build", "--target-dir", str(self.root / "explicit target")],
        ]
        for index, args in enumerate(requests):
            with self.subTest(args=args):
                checkout = worktree(f"inspect-{index}")
                before = {p.relative_to(self.cache) for p in self.cache.rglob("*")}
                target = select_in(checkout, *args)
                self.assertFalse(target.exists())
                self.assertEqual(
                    {p.relative_to(self.cache) for p in self.cache.rglob("*")}, before
                )
                prepared = select_in(checkout, "--cargo", "build", "--locked")
                self.assertEqual(prepared, target)
                for path in outputs:
                    self.assertEqual((target / path).read_bytes(), b"compiled")

    def test_devenv_selects_before_the_hook_and_prepares_only_the_build(self):
        worktree, select_in = self.lanes()
        warm = select_in(self.checkout)
        outputs = self.build_unit(warm, "dep-0123456789abcdef")
        lane = worktree("nested")
        target = select_in(lane, "--select-only")
        # A stand-in prints the actual hook environment and unmodified argv.
        cargo = self.bin / "cargo"
        cargo.write_text(
            f'#!{shutil.which("bash")}\nprintf "%s\\n" "$HOOK_TARGET" "$CARGO_TARGET_DIR" "$@"\n'
        )
        cargo.chmod(0o755)
        for parent in (warm, target):
            inherited = {"CARGO_TARGET_DIR": str(parent)}
            self.enter(lane, "true", **inherited)
            self.assertEqual(
                self.enter(lane, "printenv", "HOOK_TARGET", **inherited).strip(),
                str(target),
            )
            for args in (["nextest", "--help"], ["build", "--target-dir=custom dir"]):
                output = self.enter(lane, "env", "cargo", *args, **inherited)
                self.assertEqual(output.splitlines(), [str(target), str(target), *args])
        self.assertEqual(
            self.enter(lane, "cargo", "build", CARGO_TARGET_DIR="target").splitlines(),
            ["target", "target", "build"],
        )
        for prefix in (["env"], ["env", "env"], ["env", "CI=true", "env", "--"]):
            output = self.enter(
                lane, *prefix, "CARGO_TARGET_DIR=lease", "cargo", "test"
            )
            self.assertEqual(output.splitlines(), [str(target), "lease", "test"])
            self.enter(lane, *prefix, "cargo", "metadata")
        self.assertFalse(target.parent.exists())
        self.enter(lane, "cargo", "xtask", "--help", CARGO_TARGET_DIR=str(target))
        self.assertTrue((target / outputs[0]).exists())
        self.assertEqual((target.parent / "checkout").read_text(), f"{lane}\n")

    def test_direnv_prepares_fresh_checkout_and_drops_parent_slot(self):
        worktree, select_in = self.lanes()
        warm = select_in(worktree("warm"))
        outputs = self.build_unit(warm, "dep-0123456789abcdef")
        target = select_in(self.checkout, "--select-only")
        script = f"""
            use_flake() {{ test -z "${{CARGO_TARGET_DIR:-}}" || return 1; }}
            source "{self.direnv}"
            use_flake || exit 1
            printf '%s' "$CARGO_TARGET_DIR"
        """
        result = self.run_bash(script, env=dict(self.env, CARGO_TARGET_DIR=str(warm)))
        self.assertEqual(result.stdout, str(target))
        self.assertTrue((target / outputs[0]).exists())
        self.assertFalse((target / outputs[0]).samefile(warm / outputs[0]))

    def test_direnv_preserves_profile_and_batches_input_roots_per_nested_call(self):
        (self.checkout / "Cargo.toml").touch()
        self.provision()
        store = self.bin / "nix-store"
        store.write_text(
            f'#!{shutil.which("bash")}\necho "batch $*" >&2\nexit "$FAIL_BATCH"\n'
        )
        store.chmod(0o755)
        script = f"""
            set -eu
            _nix_direnv_nix="{self.bin}/nix"
            _nix() {{ echo "inline $*" >&2; }}
            direnv_layout_dir() {{ echo "/$layout"; }}
            use_flake() {{
                _nix_add_gcroot "/$layout/tmp" "/$layout/profile"
                _nix_add_gcroot "/store/$layout" "/$layout/flake-inputs/$layout"
                _nix_add_gcroot "/store/$layout" "/$layout/flake-inputs/$layout"
                if [ "$layout" = outer ]; then
                    layout=inner use_flake || test "$?" = 7
                fi
                return 7
            }}
            source "{self.direnv}"
            layout=outer
            use_flake || test "$?" = 7
        """
        for failure in ("0", "1"):
            result = self.run_bash(script, env=dict(self.env, FAIL_BATCH=failure))
            expected = [
                f"inline build --out-link /{name}/profile /{name}/tmp"
                for name in ("outer", "inner")
            ]
            for name in ("inner", "outer"):
                expected.append(
                    f"batch --add-root /{name}/flake-inputs/input --indirect --realise /store/{name}"
                )
                if failure == "1":
                    expected.append(
                        f"inline build --out-link /{name}/flake-inputs/{name} /store/{name}"
                    )
            self.assertEqual(result.stderr.splitlines(), expected)
            self.assertFalse((self.cache / str(os.getuid())).exists())

    def test_build_aliases_and_xtask_keep_dependency_preparation(self):
        worktree, select_in = self.lanes()
        seed = select_in(worktree("warm"))
        outputs = self.build_unit(seed, "dep-0123456789abcdef")
        for index, args in enumerate(
            [
                ["build"],
                ["check", "--all-targets"],
                ["test", "--no-run"],
                ["nextest", "list"],
                ["xtask", "--help"],
                ["custom-alias"],
                ["run", "--", "--target-dir", "application"],
            ]
        ):
            with self.subTest(args=args):
                target = select_in(worktree(f"build-{index}"), "--cargo", *args)
                for path in outputs:
                    self.assertEqual((target / path).read_bytes(), b"compiled")

    def test_gate_exports_only_external_units_from_one_idle_build(self):
        self.lanes()
        source = self.root / "build"
        destination = self.root / "seed"
        destination.mkdir()
        dep = self.build_unit(source, "dep-0123456789abcdef")
        member = self.build_unit(source, "member-3333333333333333")
        with (self.checkout / "Cargo.lock").open("a") as lock:
            for name in ("remote", "mixed"):
                lock.write(
                    f'[[package]]\nname = "{name}"\nsource = "git+https://example.org"\n'
                )
            lock.write('[[package]]\nname = "mixed"\nsource = "registry+example"\n')
        remote = self.build_unit(source, "remote-4444444444444444")
        mixed = self.build_unit(source, "mixed-5555555555555555")
        command = ["bash", SELECTOR, "--seed-dependencies", source, destination]
        subprocess.run(command, cwd=self.checkout, env=self.env, check=True)
        for path in dep + remote + mixed:
            self.assertEqual(
                (destination / path).read_bytes(), (source / path).read_bytes()
            )
        for path in member:
            self.assertFalse((destination / path).exists())
        self.assertNotEqual(
            subprocess.run(command, cwd=self.checkout, env=self.env).returncode, 0
        )

    def test_a_seed_offers_only_what_both_locks_pin_alike(self):
        self.lanes()
        source = self.root / "build"

        def package(name, version="1.0.0", source=None, checksum=None, uses=()):
            fields = {"name": name, "version": version}
            fields |= {"source": source} if source else {}
            fields |= {"checksum": checksum} if checksum else {}
            lines = "".join(f'{key} = "{value}"\n' for key, value in fields.items())
            needs = "".join(f' "{name}",\n' for name in uses)
            return f"[[package]]\n{lines}dependencies = [\n{needs}]\n\n"

        registry = "registry+https://example.org/index"
        git = "git+https://example.org/shared?branch=master#"
        kept = [
            package("same", source=registry, checksum="aa"),
            package("same-git", source=git + "1" * 40, uses=["same"]),
            # Pinned alike, but built on something that moved.
            package("above", source=registry, checksum="aa", uses=["moved"]),
            package("higher", source=registry, checksum="aa", uses=["above 1.0.0"]),
        ]
        before = [
            package("resummed", source=registry, checksum="aa"),
            package("moved", source=git + "1" * 40),
            package("newer", source=registry, checksum="aa"),
            package("local", source=registry, checksum="aa"),
            package("gone", source=registry, checksum="aa"),
        ]
        after = [
            package("resummed", source=registry, checksum="bb"),
            package("moved", source=git + "2" * 40),
            package("newer", version="1.0.1", source=registry, checksum="aa"),
            package("local"),
        ]
        saved = self.root / "saved.lock"
        saved.write_text("version = 4\n\n" + "".join(kept + before))
        (self.checkout / "Cargo.lock").write_text(
            "version = 4\n\n" + "".join(kept + after)
        )
        names = ("same", "same-git", "above", "higher")
        names += ("resummed", "moved", "newer", "local", "gone")
        built = {
            name: self.build_unit(source, f"{name}-{index:016x}")
            for index, name in enumerate(names)
        }
        destination = self.root / "seed"
        destination.mkdir()
        subprocess.run(
            ["bash", SELECTOR, "--seed-dependencies", source, destination, saved],
            cwd=self.checkout,
            env=self.env,
            check=True,
        )
        offered = {
            name
            for name, outputs in built.items()
            if any((destination / path).exists() for path in outputs)
        }
        self.assertEqual(offered, {"same", "same-git"})

    def test_a_new_checkout_gets_the_dependency_units_of_warm_targets(self):
        worktree, select_in = self.lanes()
        master = worktree("master")
        seed = select_in(master)
        dep = "dep-0123456789abcdef"
        outputs = self.build_unit(seed, dep)
        cross = self.build_unit(
            seed, "dep-1111111111111111", profile="aarch64-unknown-linux-gnu/debug"
        )
        # A build script's compiled program and its run output live in
        # build/<unit>/; an empty output directory keeps its mode.
        script = seed / "debug" / "build" / "dep-2222222222222222"
        (script / "out").mkdir(parents=True)
        (script / "out" / "generated.rs").write_text("generated")
        (script / "empty").mkdir()
        (script / "empty").chmod(0o750)
        (seed / "debug" / ".fingerprint" / "dep-2222222222222222").mkdir()
        # Path packages are fresh by mtime, so another checkout's build of
        # them is never offered; neither is state outside the units.
        member = self.build_unit(seed, "member-3333333333333333")
        removed = self.build_unit(seed, "old-member-4444444444444444")
        (seed / "debug" / "incremental" / "member-x").mkdir(parents=True)
        (seed / "debug" / "libmember.rlib").write_bytes(b"uplifted")
        (seed / ".rustc_info.json").write_text("stale probe")
        (seed / "tmp").mkdir()
        (seed / "tmp" / "test-state").write_bytes(b"stale test state")

        target = select_in(worktree("lane"))
        self.assertNotEqual(target, seed)
        for path in [
            *outputs,
            *cross,
            Path("debug/build/dep-2222222222222222/out/generated.rs"),
        ]:
            self.assertEqual((target / path).read_bytes(), (seed / path).read_bytes())
        for unit in (dep, "dep-2222222222222222"):
            self.assertTrue((target / "debug" / ".fingerprint" / unit).is_dir())
        empty = target / "debug" / "build" / "dep-2222222222222222" / "empty"
        self.assertEqual(empty.stat().st_mode & 0o777, 0o750)
        for path in [
            *member,
            *removed,
            Path("debug/.fingerprint/old-member-4444444444444444"),
            Path("debug/.fingerprint/member-3333333333333333"),
            Path("debug/incremental"),
            Path("debug/libmember.rlib"),
            Path(".rustc_info.json"),
            Path("tmp"),
        ]:
            self.assertFalse((target / path).exists(), path)
        self.assertTrue((target / "CACHEDIR.TAG").exists())
        self.assertEqual(
            sorted(p.name for p in target.parent.iterdir()), ["checkout", "target"]
        )

        # A unit the target already has is never replaced.
        (target / outputs[0]).write_bytes(b"rebuilt")
        os.utime(seed / "debug" / ".fingerprint", None)
        self.assertEqual(select_in(self.root / "lane"), target)
        self.assertEqual((target / outputs[0]).read_bytes(), b"rebuilt")

    def test_a_populated_target_keeps_one_builds_dependency_set(self):
        worktree, select_in = self.lanes()
        master = worktree("master")
        seed = select_in(master)
        same_name = "dep-0123456789abcdef"
        original = self.build_unit(seed, same_name, content=b"dependency A")
        lane = worktree("lane")
        target = select_in(lane)
        # The filename is unchanged, but this producer now has another build.
        self.build_unit(seed, same_name, content=b"dependency B")
        incoming = self.build_unit(seed, "dep-fedcba9876543210", content=b"requires B")
        select_in(lane)
        for path in original:
            self.assertEqual((target / path).read_bytes(), b"dependency A")
        for path in incoming:
            self.assertFalse((target / path).exists(), path)
        # Cargo's removal of an artifact is not an invitation to reseed it.
        (target / original[0]).unlink()
        select_in(lane)
        self.assertFalse((target / original[0]).exists())

    def test_a_target_seeds_from_the_most_recently_built_idle_target(self):
        worktree, select_in = self.lanes()
        # Empty targets first, so none is seeded from another.
        targets = {name: select_in(worktree(name)) for name in ["old", "a", "b", "c"]}
        for i, name in enumerate(targets):
            self.build_unit(targets[name], f"dep-{i + 2:016x}")
            os.utime(targets[name] / "debug", (1_000_000_000 + i,) * 2)
        target = select_in(worktree("lane"))
        have = {p.name for p in (target / "debug" / ".fingerprint").iterdir()}
        self.assertEqual(have, {"dep-0000000000000005"})
        # A busy source is skipped for the next most recent idle one. The
        # target just seeded is made older, so it is not a candidate itself.
        os.utime(target / "debug", (999_999_999,) * 2)
        with (targets["c"] / "debug" / ".cargo-lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            fallback = select_in(worktree("fallback"))
        have = {p.name for p in (fallback / "debug" / ".fingerprint").iterdir()}
        self.assertEqual(have, {"dep-0000000000000004"})

    def test_a_locked_checkout_starts_empty(self):
        worktree, select_in = self.lanes()
        self.build_unit(select_in(worktree("source")), "dep-0123456789abcdef")
        slot = worktree("slot")
        subprocess.run(["git", "-C", slot, "worktree", "lock", slot], check=True)
        self.assertFalse((select_in(slot) / "debug" / ".fingerprint").exists())
        unlocked = select_in(worktree("lane"))
        self.assertTrue((unlocked / "debug" / ".fingerprint").exists())

    def test_busy_targets_do_not_hide_an_older_idle_source(self):
        worktree, select_in = self.lanes()
        older = select_in(worktree("idle"))
        busy = [select_in(worktree(f"busy-{i}")) for i in range(3)]
        outputs = self.build_unit(older, "dep-0123456789abcdef", content=b"idle")
        os.utime(older / "debug", (1_000_000_000,) * 2)
        for target in busy:
            self.build_unit(target, "dep-0123456789abcdef")
            lock = (target / "debug" / ".cargo-lock").open("w")
            self.addCleanup(lock.close)
            fcntl.flock(lock, fcntl.LOCK_EX)
        target = select_in(self.checkout)
        self.assertEqual((target / outputs[0]).read_bytes(), b"idle")

    def test_matching_lockfile_precedes_recency_with_fallback(self):
        worktree, select_in = self.lanes()
        older = select_in(worktree("matching"))
        newer = worktree("different")
        (newer / "Cargo.lock").write_text(self.LOCK + "# different resolution\n")
        other = select_in(newer)
        outputs = self.build_unit(older, "dep-0123456789abcdef", content=b"match")
        self.build_unit(other, "dep-0123456789abcdef", content=b"fallback")
        os.utime(older / "debug", (1_000_000_000,) * 2)
        with (older / "debug" / ".cargo-lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            fallback = select_in(worktree("fallback"))
            self.assertEqual((fallback / outputs[0]).read_bytes(), b"fallback")
        # The seeded copy has the same lockfile. Keep it behind the original.
        os.utime(fallback / "debug", (999_999_999,) * 2)
        target = select_in(self.checkout)
        self.assertEqual((target / outputs[0]).read_bytes(), b"match")

    def test_a_newer_target_from_an_unrelated_repository_is_not_a_donor(self):
        worktree, select_in = self.lanes()
        sibling = select_in(worktree("sibling"))
        outputs = self.build_unit(sibling, "dep-0123456789abcdef")
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        (unrelated / "Cargo.lock").write_text(self.LOCK)
        other = self.make_target(unrelated) / "target"
        self.build_unit(other, "dep-0123456789abcdef", content=b"unrelated")
        os.utime(sibling / "debug", (1_000_000_000,) * 2)
        target = select_in(self.checkout)
        self.assertEqual((target / outputs[0]).read_bytes(), b"compiled")

    def test_a_slot_cannot_redirect_writes_into_another_checkout(self):
        worktree, select_in = self.lanes()
        sibling = select_in(worktree("sibling"))
        target = select_in(self.checkout, "--select-only")
        target.parent.mkdir()
        target.symlink_to(sibling)
        self.assertNotEqual(self.select("--cargo", "build", check=False).returncode, 0)
        self.assertNotEqual(self.select("--select-only", check=False).returncode, 0)
        self.assertFalse((target.parent / "checkout").exists())

    def test_a_busy_source_or_empty_destination_is_not_seeded_until_idle(self):
        worktree, select_in = self.lanes()
        master = worktree("master")
        seed = select_in(master)
        outputs = self.build_unit(seed, "dep-0123456789abcdef")
        lane = worktree("lane")
        with (seed / "debug" / ".cargo-lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            target = select_in(lane, "--cargo", "build")
            self.assertTrue((target / "CACHEDIR.TAG").exists())
            self.assertFalse((target / outputs[0]).exists())
        with (target / "debug" / ".cargo-lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            select_in(lane, "--cargo", "xtask", "check")
            self.assertFalse((target / outputs[0]).exists())
        self.assertEqual(select_in(lane, "--cargo", "build"), target)
        self.assertTrue((target / outputs[0]).exists())

    def test_selection_needs_no_privileged_tree_search(self):
        self.provision()
        env = dict(self.env, DENY_TREE_SEARCH="1")
        denied = self.run_bash(
            'btrfs subvolume show "$SINNIX_CARGO_CACHE_ROOT"', env=env, check=False
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertTrue(Path(self.select(env=env).stdout.strip()).is_dir())

    def test_only_a_real_subvolume_root_is_selected(self):
        self.provision()
        for fields in [{"FIXTURE_FILESYSTEM": "tmpfs"}, {"FIXTURE_INODE": "257"}]:
            self.assertNotEqual(
                self.select(env=dict(self.env, **fields), check=False).returncode, 0
            )

    def test_direnv_leaves_incremental_policy_to_cargo_and_its_caller(self):
        for cargo in (True, False):
            manifest = self.checkout / "Cargo.toml"
            if cargo:
                manifest.touch()
            else:
                manifest.unlink()
            for explicit in (None, "0", "1"):
                env = dict(self.env, CARGO_TARGET_DIR=str(self.root / "leased"))
                env.pop("CARGO_INCREMENTAL", None)
                if explicit is not None:
                    env["CARGO_INCREMENTAL"] = explicit
                script = f"""
                    source "{self.direnv}"
                    _sinnix_project_environment_setup
                    printf '%s' "${{CARGO_INCREMENTAL-unset}}"
                """
                expected = explicit or "unset"
                self.assertEqual(self.run_bash(script, env=env).stdout, expected)

    def test_direnv_routes_cargo_checkouts_and_preserves_shell_environment(self):
        self.provision()
        (self.checkout / "Cargo.toml").touch()
        # Exercise the real use_flake wrapper before and after a product shell.
        script = f"""
            use_flake() {{
                export DATABASE_URL="postgresql:///fixture"
                export PGHOST="$PWD/socket"
            }}
            source "{self.direnv}"
            use_flake
            printf '%s\\n' "$CARGO_TARGET_DIR" "$DATABASE_URL" "$PGHOST"
        """
        out = self.run_bash(script).stdout.splitlines()
        self.assertTrue(Path(out[0]).is_relative_to(self.cache))
        self.assertEqual(
            out[1:], ["postgresql:///fixture", str(self.checkout / "socket")]
        )
        explicit = dict(self.env, CARGO_TARGET_DIR=str(self.root / "leased"))
        self.assertEqual(
            self.run_bash(script, env=explicit).stdout.splitlines()[0],
            explicit["CARGO_TARGET_DIR"],
        )

    def test_direnv_leaves_non_cargo_checkouts_alone(self):
        script = f"""
            source "{self.direnv}"
            _sinnix_project_environment_setup
            test -z "$CARGO_TARGET_DIR"
        """
        self.run_bash(script)
        self.assertFalse(self.cache.exists())

    def test_selection_records_its_checkout_for_release(self):
        self.provision()
        target = Path(self.select().stdout.strip())
        marker = target.parent / "checkout"
        self.assertEqual(marker.read_text(), f"{self.checkout.resolve()}\n")

    def make_target(self, checkout, *, marked=True):
        name = hashlib.sha256(str(checkout).encode()).hexdigest()[:32]
        entry = self.cache / str(os.getuid()) / name
        (entry / "target" / "debug" / "deps").mkdir(parents=True)
        (entry / "target" / "debug" / ".cargo-lock").touch()
        if marked:
            (entry / "checkout").write_text(f"{checkout}\n")
        return entry

    def release(self, *checkouts, check=True):
        return self.select("--release", *map(str, checkouts), check=check)

    def release_orphans(self):
        return self.select("--release-orphans")

    def test_existing_checkouts_keep_their_targets(self):
        self.provision()
        own = self.make_target(self.checkout.resolve())
        no_git = self.root / "source-without-git"
        no_git.mkdir()
        source = self.make_target(no_git)
        link = self.root / "retained-link"
        link.symlink_to(self.root / "unavailable-source", target_is_directory=True)
        linked = self.make_target(link)
        self.release_orphans()
        refused = self.release(self.checkout.resolve(), no_git, link, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("still exists", refused.stderr)
        for entry in (own, source, linked):
            self.assertTrue((entry / "target" / "debug" / ".cargo-lock").exists())

    def test_unknown_checkout_markers_are_kept(self):
        self.provision()
        unmarked = self.make_target(self.root / "unmarked", marked=False)
        mismatched = self.make_target(self.root / "mismatched")
        (mismatched / "checkout").write_text(str(self.root / "other") + "\n")
        blank = self.make_target(self.root / "blank")
        (blank / "checkout").write_text("")
        relative = self.make_target(Path("relative"))
        linked = self.make_target(self.root / "linked-marker")
        marker = linked / "checkout"
        contents = marker.read_text()
        marker.unlink()
        external = self.root / "external-marker"
        external.write_text(contents)
        marker.symlink_to(external)
        self.release_orphans()
        self.release(self.root / "mismatched", self.root / "linked-marker")
        for entry in (unmarked, mismatched, blank, relative, linked):
            self.assertTrue(entry.exists())

    def test_a_removed_checkout_releases_its_target_unless_a_build_holds_it(self):
        self.provision()
        removed = self.make_target(self.root / "removed")
        other = self.make_target(self.root / "other-removed")
        busy = self.make_target(self.root / "busy")
        lock = (busy / "target" / "debug" / ".cargo-lock").open()
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        output = self.release(self.root / "removed").stdout
        self.assertFalse(removed.exists())
        self.assertTrue(other.exists(), "a named release touches only its checkout")
        self.assertIn("released the target of removed checkout", output)
        self.assertNotEqual(self.release(self.root / "busy", check=False).returncode, 0)
        self.release_orphans()
        self.assertFalse(other.exists())
        self.assertTrue(busy.exists())
        self.assertFalse(
            any(p.name.startswith(".evicting.") for p in removed.parent.iterdir())
        )

    def test_an_interrupted_release_gets_the_same_checks(self):
        self.provision()
        entries = [
            self.make_target(self.checkout.resolve()),
            self.make_target(self.root / "unknown", marked=False),
            self.make_target(self.root / "removed"),
            self.make_target(self.root / "locked"),
        ]
        renamed = []
        for entry in entries:
            trash = entry.with_name(".evicting." + entry.name)
            entry.rename(trash)
            renamed.append(trash)
        lock = (renamed[-1] / "target" / "debug" / ".cargo-lock").open()
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        self.release_orphans()
        # Retired already, so an existing checkout does not keep it.
        self.assertFalse(renamed[0].exists())
        self.assertFalse(renamed[2].exists())
        for index in (1, 3):
            self.assertTrue(renamed[index].exists())

    def test_an_idle_checkout_is_evicted_only_when_no_build_or_selection_holds_it(self):
        self.provision()
        checkout = self.checkout.resolve()
        entry = self.make_target(checkout)
        release = entry / "target" / "release"
        release.mkdir()
        (release / ".cargo-lock").touch()
        held = (release / ".cargo-lock").open()
        fcntl.flock(held, fcntl.LOCK_EX)
        refused = self.select("--evict", str(checkout), check=False)
        held.close()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("a build holds", refused.stderr)
        self.assertTrue(entry.exists(), "a release build keeps its target")
        selecting = (entry.parent / f".{entry.name}.lock").open("a")
        fcntl.flock(selecting, fcntl.LOCK_SH)
        refused = self.select("--evict", str(checkout), check=False)
        selecting.close()
        self.assertNotEqual(refused.returncode, 0)
        self.assertTrue(entry.exists(), "a selection in progress keeps its target")
        other = self.make_target(self.root / "removed-elsewhere")
        (other / "checkout").write_text(f"{checkout}\n")  # mismatched hash
        output = self.select("--evict", str(checkout)).stdout
        self.assertIn("released the target of idle checkout", output)
        self.assertFalse(entry.exists())
        self.assertTrue(other.exists())
        self.assertNotEqual(
            self.select("--evict", str(self.root / "absent"), check=False).returncode, 0
        )

    def test_a_failed_removal_is_reported_as_a_failure(self):
        self.provision()
        entry = self.make_target(self.root / "removed")
        stuck = entry / "target" / "debug" / "deps"
        (stuck / "artifact").write_text("x")
        stuck.chmod(0o500)
        self.addCleanup(
            lambda: [p.chmod(0o700) for p in self.cache.rglob("*") if p.is_dir()]
        )
        result = self.release(self.root / "removed", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("released", result.stdout)

    def test_making_a_new_target_releases_those_of_removed_checkouts(self):
        self.provision()
        orphan = self.make_target(self.root / "removed-earlier")
        kept = self.make_target(self.checkout.resolve())
        shutil.rmtree(kept)  # this checkout's target is the one being made
        (self.checkout / "Cargo.toml").write_text("")
        self.select()
        deadline = time.monotonic() + 10
        while orphan.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(orphan.exists())

    def test_stale_incremental_directories_are_pruned_per_crate(self):
        self.provision()
        entry = self.make_target(self.checkout.resolve())
        incremental = entry / "target" / "debug" / "incremental"
        now = time.time()
        for crate, count in (("store", 8), ("model", 2)):
            for age in range(count):
                unit = incremental / f"{crate}-{age:013d}"
                (unit / "s-session").mkdir(parents=True)
                os.utime(unit, (now - age * 60, now - age * 60))
        unrelated = incremental / "not a unit"
        unrelated.mkdir()
        target = entry / "target"
        refused = self.select("--prune", str(self.root), check=False)
        self.assertNotEqual(refused.returncode, 0)
        lock = (target / "debug" / ".cargo-lock").open()
        fcntl.flock(lock, fcntl.LOCK_EX)
        self.select("--prune", str(target))
        self.assertEqual(len(list(incremental.iterdir())), 11, "a held lock defers it")
        lock.close()
        self.select("--prune", str(target))
        self.assertEqual(
            sorted(p.name for p in incremental.iterdir()),
            sorted(
                [f"store-{age:013d}" for age in range(6)]
                + [f"model-{age:013d}" for age in range(2)]
                + ["not a unit"]
            ),
        )

    def test_a_locked_checkout_keeps_fewer_incremental_directories(self):
        worktree, _ = self.lanes()
        slot = worktree("slot")
        subprocess.run(["git", "-C", slot, "worktree", "lock", slot], check=True)
        target = self.make_target(slot.resolve()) / "target"
        incremental = target / "debug" / "incremental"
        now = time.time()
        for age in range(8):
            unit = incremental / f"store-{age:013d}"
            (unit / "s-session").mkdir(parents=True)
            os.utime(unit, (now - age * 60, now - age * 60))
        self.select("--prune", str(target))
        self.assertEqual(
            sorted(p.name for p in incremental.iterdir()),
            [f"store-{age:013d}" for age in range(3)],
        )

    def test_old_builds_are_pruned_per_crate_except_registry_crates(self):
        self.provision()
        entry = self.make_target(self.checkout.resolve())
        debug = entry / "target" / "debug"
        now = time.time()
        registry = "/home/user/.cargo/registry/src/index-0/dep-1.0.0/src/lib.rs"
        builds = {
            "own_store": ("crates/store/src/lib.rs", 14),
            "shared-tool": ("/home/user/.cargo/git/checkouts/s-0/1/src/main.rs", 13),
            "dep": (registry, 14),
        }
        for crate, (source, count) in builds.items():
            for age in range(count):
                unit = f"{crate}-{len(crate):08x}{age:08x}"
                (debug / ".fingerprint" / unit).mkdir(parents=True)
                (debug / ".fingerprint" / unit / "invoked.timestamp").touch()
                (debug / "deps" / f"lib{unit}.rlib").write_text("x")
                (debug / "deps" / unit).write_text("x")
                record = debug / "deps" / f"{unit}.d"
                record.write_text(f"{debug}/deps/{unit}.d: {source}\n\n{source}:\n")
                os.utime(record, (now - age * 60, now - age * 60))
        (debug / "deps" / "rmetaAb12Cd").write_text("x")
        self.select("--prune", str(entry / "target"))

        def left(pattern):
            return {p.name for p in debug.glob(pattern)}

        for crate, kept in (("own_store", 12), ("shared-tool", 12), ("dep", 14)):
            units = {f"{crate}-{len(crate):08x}{age:08x}" for age in range(kept)}
            self.assertEqual(left(f".fingerprint/{crate}-*"), units)
            self.assertEqual(
                left(f"deps/{crate}-*"), units | {f"{unit}.d" for unit in units}
            )
            self.assertEqual(
                left(f"deps/lib{crate}-*"), {f"lib{unit}.rlib" for unit in units}
            )
        self.assertTrue((debug / "deps" / "rmetaAb12Cd").exists())

    def test_a_shared_target_is_cut_to_its_size_oldest_first(self):
        worktree, _ = self.lanes()
        slot = worktree("slot")
        target = self.make_target(slot.resolve()) / "target"
        debug, release = target / "debug", target / "release"
        (release / "deps").mkdir(parents=True)
        (release / ".cargo-lock").touch()
        now = time.time()

        def write(path, minutes):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(os.urandom(1_000_000))
            os.utime(path, (now - minutes * 60,) * 2)

        def build(profile, name, minutes, source):
            write(profile / "deps" / f"lib{name}.rlib", minutes)
            record = profile / "deps" / f"{name}.d"
            record.write_text(f"{record}: {source}\n")
            os.utime(record, (now - minutes * 60,) * 2)
            (profile / ".fingerprint" / name).mkdir(parents=True)

        registry = "/home/user/.cargo/registry/src/index-0/dep-1.0.0/src/lib.rs"
        build(debug, "dep-00000000000000aa", 90, registry)
        build(debug, "store-00000000000000bb", 50, "crates/store/src/lib.rs")
        build(debug, "model-00000000000000cc", 10, "crates/model/src/lib.rs")
        # The same hash in another profile is another build.
        build(release, "store-00000000000000bb", 20, "crates/store/src/lib.rs")
        write(debug / "incremental" / "store-0old" / "s-1" / "state", 40)
        write(debug / "incremental" / "model-0new" / "s-1" / "state", 5)

        def left():
            return sorted(
                str(unit.relative_to(target))
                for profile in (debug, release)
                for folder in (".fingerprint", "incremental")
                for unit in (profile / folder).glob("*")
            )

        everything = left()
        self.assertEqual(len(everything), 6)
        # Six units of 1 MB are there; four and a half may stay.
        limit = dict(self.env, SINNIX_CARGO_SHARED_BYTES="4500000")
        self.select("--prune", str(target), env=limit)
        self.assertEqual(left(), everything, "only a locked checkout is shared")
        subprocess.run(["git", "-C", slot, "worktree", "lock", slot], check=True)
        for profile in (debug, release):
            with (profile / ".cargo-lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.select("--prune", str(target), env=limit)
                self.assertEqual(left(), everything, "a build is running")
        self.select("--prune", str(target))
        self.assertEqual(left(), everything, "it is below the usual limit")
        self.select("--prune", str(target), env=limit)
        self.assertEqual(
            left(),
            [
                "debug/.fingerprint/dep-00000000000000aa",
                "debug/.fingerprint/model-00000000000000cc",
                "debug/incremental/model-0new",
                "release/.fingerprint/store-00000000000000bb",
            ],
        )
        self.assertFalse(list((debug / "deps").glob("*store*")))
        self.assertEqual(len(list((release / "deps").glob("*store*"))), 2)
        self.assertEqual(len(list((debug / "deps").glob("*dep-*"))), 2)


if __name__ == "__main__":
    unittest.main()
