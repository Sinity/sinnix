"""Descriptor loading: the fields agentctl reads, and the ones it refuses."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from agentctl.config import Config, ConfigError, load_config, resolve_project
from agentctl.projects import (
    ProjectCatalog,
    ProjectConfigError,
    ProjectEnvironment,
    ProjectEnvironmentError,
    load_project_adapter,
)
from conftest import TEST_POLICY, write_project


@pytest.mark.parametrize(
    "setting",
    [
        "Delegate=yes",
        "UnsetEnvironment=FIXTURE",
        "IOReadBandwidthMax=relative 20M",
        "IOWriteBandwidthMax=/realm 0",
        "IOReadBandwidthMax=/realm 20M\nUser=root",
    ],
)
def test_operation_refuses_nonlimiting_or_malformed_unit_properties(
    project_root: Path, setting: str
) -> None:
    descriptor = project_root / ".agentctl/project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(
            'exec = ["fixture-verify"]',
            'exec = ["fixture-verify"]\nunit_properties=' + json.dumps([setting]),
        )
    )
    with pytest.raises(ProjectConfigError, match="unit_properties"):
        load_project_adapter(project_root)


def test_the_fixture_descriptor_loads_every_declared_field(project_root: Path) -> None:
    project = load_project_adapter(project_root)

    assert project.project_id == "fixture"
    assert project.environment.command == ("env",)
    assert project.workspace is not None
    assert project.workspace.default_base == "origin/master"
    assert "pool" not in project.operation("nightly").catalog_row()
    verify = project.operation("verify")
    assert verify.result == "json"
    # A descriptor that declares no scratch tier gets scratch on disk.
    assert [operation.scratch for operation in project.operations] == ["nvme"] * 4
    assert [operation.name for operation in project.operations] == [
        "check",
        "nightly",
        "verify",
        "verify_quick",
    ]


@pytest.mark.parametrize(
    ("fragment", "message"),
    [
        ('[conflicts]\nexact_files = ["x"]\n', "unknown tables: conflicts"),
        ('[owner_adapters.a]\nnamespace = "a"\n', "unknown tables: owner_adapters"),
    ],
)
def test_a_table_agentctl_does_not_read_takes_the_project_out_of_service(
    tmp_path: Path, fragment: str, message: str
) -> None:
    root = write_project(tmp_path / "p")
    descriptor = root / ".agentctl" / "project.toml"
    descriptor.write_text(descriptor.read_text() + "\n" + fragment)
    with pytest.raises(ProjectConfigError, match=message):
        load_project_adapter(root)


@pytest.mark.parametrize(
    ("table", "key"),
    [
        ("environment", 'preflight = ["true"]'),
        ("environment", "preflight_timeout_seconds = 180"),
        ("workspace", 'provider = "git-worktree"'),
        ("workspace", 'identity_check = ["git", "diff"]'),
        ("workspace", "checkpoint_untracked = true"),
        ("workspace", 'verification_operations = ["check"]'),
    ],
)
def test_unknown_or_retired_fields_warn_and_load(
    tmp_path: Path, table: str, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Breaks if an unknown field takes the project out of service again: a
    descriptor written for a newer agentctl would stop every landing on the
    older one until the deploy finishes."""
    root = write_project(tmp_path / "p")
    descriptor = root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(f"[{table}]\n", f"[{table}]\n{key}\n")
    )
    project = load_project_adapter(root)
    assert project.project_id == "fixture"
    name = key.split(" =", 1)[0]
    assert f"[{table}] ignores unknown fields: {name}" in capsys.readouterr().err


def test_unknown_operation_fields_warn_and_load(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = write_project(tmp_path / "p")
    descriptor = root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text()
        + '[operations.check.parameters.apply]\ntype = "bool"\nflag = "--apply"\n'
    )
    load_project_adapter(root)
    err = capsys.readouterr().err
    assert "operation check ignores unknown fields: parameters" in err


@pytest.mark.parametrize("retired", ["none", "tmpfs"])
def test_a_retired_scratch_tier_falls_back_to_disk_scratch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], retired: str
) -> None:
    root = write_project(tmp_path / "p")
    descriptor = root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text()
        + f'\n[operations.old]\ndescription = "x"\nexec = ["x"]\nscratch = "{retired}"\n'
    )
    assert load_project_adapter(root).operation("old").scratch == "nvme"
    assert f'ignores unknown fields: scratch = "{retired}"' in capsys.readouterr().err


@pytest.mark.parametrize(
    ("fragment", "message"),
    [
        (
            '[operations.bad]\ndescription = "x"\nexec = ["x"]\nresult = "last-message"\n',
            "result is invalid",
        ),
        ('[operations.bad]\ndescription = "x"\nexec = []\n', "non-empty list"),
        (
            '[operations.bad]\ndescription = "x"\nexec = ["x"]\ncache = "bad"\n',
            "cache is invalid",
        ),
        (
            '[operations.bad]\ndescription = "x"\nexec = ["x"]\nscratch = "ssd"\n',
            "scratch is invalid",
        ),
        (
            '[operations.bad]\ndescription = "x"\nexec = ["x"]\narguments = "maybe"\n',
            "arguments is invalid",
        ),
    ],
)
def test_malformed_operations_are_typed_refusals(
    tmp_path: Path, fragment: str, message: str
) -> None:
    root = write_project(tmp_path / "p")
    descriptor = root / ".agentctl" / "project.toml"
    descriptor.write_text(descriptor.read_text() + "\n" + fragment)
    with pytest.raises(ProjectConfigError, match=message):
        load_project_adapter(root)


def test_a_declared_scratch_tier_is_carried_by_the_operation(tmp_path: Path) -> None:
    root = write_project(tmp_path / "p")
    descriptor = root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text()
        + '\n[operations.heavy]\ndescription = "x"\nexec = ["x"]\nscratch = "nvme"\n'
    )

    project = load_project_adapter(root)

    assert project.operation("heavy").scratch == "nvme"
    assert project.operation("heavy").catalog_row()["scratch"] == "nvme"
    assert project.operation("check").scratch == "nvme"


def test_a_required_variable_missing_at_launch_fails_loudly(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    descriptor = project_root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(
            'inherit = ["PATH"]',
            'inherit = ["PATH", "FIXTURE_TOKEN"]\nrequire = ["FIXTURE_TOKEN"]',
        )
    )
    project = load_project_adapter(project_root)
    monkeypatch.delenv("FIXTURE_TOKEN", raising=False)

    with pytest.raises(ProjectEnvironmentError, match="FIXTURE_TOKEN"):
        project.environment.values()

    monkeypatch.setenv("FIXTURE_TOKEN", "t")
    values = project.environment.values()
    assert values["FIXTURE_TOKEN"] == "t"
    assert values["GIT_OPTIONAL_LOCKS"] == "0"


@pytest.mark.parametrize("name", ["ONE TWO", "ONE=value", "1NAME", "ONE\nTWO"])
def test_unset_requires_variable_names(project_root: Path, name: str) -> None:
    descriptor = project_root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(
            'inherit = ["PATH"]', f'inherit = ["PATH"]\nunset = {json.dumps([name])}'
        )
    )
    with pytest.raises(ProjectConfigError, match=r"environment\.unset"):
        load_project_adapter(project_root)


def test_a_tolerant_catalog_reports_a_broken_root_without_hiding_the_others(
    tmp_path: Path, project_root: Path
) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".agentctl").mkdir()
    (broken / ".agentctl" / "project.toml").write_text("schema = 2\n")

    catalog = ProjectCatalog([project_root, broken], tolerant=True)

    assert [row["id"] for row in catalog.list()] == ["fixture"]
    assert str(broken) in catalog.unavailable
    with pytest.raises(KeyError, match="out of service"):
        catalog.get("broken")
    with pytest.raises(ProjectConfigError):
        ProjectCatalog([project_root, broken])


def test_config_reads_the_host_file_and_resolves_projects_by_id_or_path(
    tmp_path: Path, project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    location = tmp_path / "agentctl.json"
    location.write_text(
        '{"resource_policy":{"headroom":2,"reserve":0.05,"protected_mib":0},"project_roots": ["%s"], "agent_runner": "/r/run.sh", "event_spool": "/e/events.jsonl", "state_dir": "/s", "agentctl": "/bin/agentctl"}'
        % project_root
    )
    monkeypatch.setenv("AGENTCTL_CONFIG", str(location))

    config = load_config()

    assert config.project_roots == (project_root,)
    assert config.jobs_dir == Path("/s/jobs")
    assert resolve_project(config, "fixture").root == project_root
    monkeypatch.setattr(
        Config, "catalog", lambda _: pytest.fail("path selection loaded the catalog")
    )
    assert resolve_project(config, str(project_root)).root == project_root
    nested = project_root / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert resolve_project(config, None).root == project_root


def test_a_project_named_from_inside_its_worktree_is_that_worktree(
    tmp_path: Path, project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    location = tmp_path / "agentctl.json"
    location.write_text(
        '{"resource_policy":{"headroom":2,"reserve":0.05,"protected_mib":0},"project_roots": ["%s"]}'
        % project_root
    )
    monkeypatch.setenv("AGENTCTL_CONFIG", str(location))
    config = load_config()
    worktree = tmp_path / "worktree"
    shutil.copytree(project_root, worktree)
    other = tmp_path / "other"
    shutil.copytree(project_root, other)
    descriptor = other / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace('id = "fixture"', 'id = "another"', 1)
    )

    monkeypatch.chdir(worktree)
    assert resolve_project(config, "fixture").root == worktree
    monkeypatch.chdir(other)
    assert resolve_project(config, "fixture").root == project_root
    monkeypatch.chdir(tmp_path)
    assert resolve_project(config, "fixture").root == project_root
    monkeypatch.chdir(worktree)
    assert resolve_project(config, str(project_root)).root == project_root


def test_an_absent_config_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCTL_CONFIG", str(tmp_path / "missing.json"))
    with pytest.raises(ConfigError, match="could not read"):
        load_config()
    location = tmp_path / "missing.json"
    location.write_text("{}")
    with pytest.raises(ConfigError, match="resource_policy"):
        load_config()


def test_config_adds_agentctl_projects_from_private_runtime_catalog(
    tmp_path: Path, project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private_root = write_project(tmp_path / "private-project")
    descriptor = private_root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace('id = "fixture"', 'id = "private_fixture"', 1)
    )
    catalog = tmp_path / "private-projects.json"
    catalog.write_text(
        json.dumps(
            {
                "projects": {
                    "private_fixture": {
                        "path": str(private_root),
                        "agentctl": True,
                    },
                    "task-only": {
                        "path": str(tmp_path / "task-only"),
                        "agentctl": False,
                    },
                },
                "links": {"/home/fixture/.local/share/private": "/realm/state/private"},
            }
        )
    )
    location = tmp_path / "agentctl.json"
    location.write_text(
        json.dumps(
            {
                "resource_policy": TEST_POLICY,
                "project_roots": [str(project_root)],
                "private_project_catalog": str(catalog),
            }
        )
    )
    monkeypatch.setenv("AGENTCTL_CONFIG", str(location))

    config = load_config()

    assert config.project_roots == (project_root, private_root)
    assert config.catalog(tolerant=False).get("private_fixture").root == private_root


def test_config_rejects_duplicate_private_project_roots(
    tmp_path: Path, project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = tmp_path / "private-projects.json"
    catalog.write_text(
        json.dumps(
            {"projects": {"duplicate": {"path": str(project_root), "agentctl": True}}}
        )
    )
    location = tmp_path / "agentctl.json"
    location.write_text(
        json.dumps(
            {
                "resource_policy": TEST_POLICY,
                "project_roots": [str(project_root)],
                "private_project_catalog": str(catalog),
            }
        )
    )
    monkeypatch.setenv("AGENTCTL_CONFIG", str(location))

    with pytest.raises(ConfigError, match="must be unique"):
        load_config()


def test_nix_develop_cache_inputs_route_jobs_through_the_cached_realization(
    tmp_path: Path,
) -> None:
    """Anti-vacuity: drop the cache_inputs branch in command_for and the job
    argv falls back to the declared `nix develop` command."""
    root = write_project(tmp_path / "p")
    descriptor = root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(
            'kind = "plain"\ncommand = ["env"]',
            'kind = "nix-develop"\ncommand = ["nix", "develop", "--command"]\n'
            'cache_inputs = ["flake.nix", "flake.lock", "nix"]',
        )
    )

    project = load_project_adapter(root)

    assert project.environment.command_for(("pytest", "-q")) == (
        "agentctl-devenv",
        "--input=flake.nix",
        "--input=flake.lock",
        "--input=nix",
        "--",
        "pytest",
        "-q",
    )
    assert project.environment.catalog_row()["cache_inputs"] == [
        "flake.nix",
        "flake.lock",
        "nix",
    ]


@pytest.mark.parametrize(
    ("replacement", "match"),
    [
        (
            'kind = "plain"\ncommand = ["env"]\ncache_inputs = ["flake.nix"]',
            "only to kind",
        ),
        (
            'kind = "nix-develop"\ncommand = ["env"]\ncache_inputs = ["../flake.nix"]',
            "repository-relative",
        ),
    ],
)
def test_cache_inputs_are_validated(
    tmp_path: Path, replacement: str, match: str
) -> None:
    root = write_project(tmp_path / "p")
    descriptor = root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace('kind = "plain"\ncommand = ["env"]', replacement)
    )
    with pytest.raises(ProjectConfigError, match=match):
        load_project_adapter(root)


@pytest.mark.parametrize("value", [[], {"FIXTURE_ROOT": 42}])
def test_host_environment_rejects_malformed_values(
    tmp_path: Path, value: object
) -> None:
    import json

    location = tmp_path / "agentctl.json"
    location.write_text(
        json.dumps({"resource_policy": TEST_POLICY, "inherited_environment": value})
    )
    with pytest.raises(ConfigError, match="inherited_environment"):
        load_config(location)


def test_host_environment_is_loaded_without_requiring_a_caller_value(
    tmp_path: Path,
) -> None:
    import json

    location = tmp_path / "agentctl.json"
    location.write_text(
        json.dumps(
            {
                "resource_policy": TEST_POLICY,
                "inherited_environment": {"FIXTURE_ROOT": "/current"},
            }
        )
    )
    assert load_config(location).inherited_environment == {"FIXTURE_ROOT": "/current"}


def test_retired_reviewer_policy_cannot_disable_native_operations(project_root, capsys):
    descriptor = project_root / ".agentctl/project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(
            "[workspace]\n",
            "[workspace]\nreview = [123]\nverify = false\npublish = 42\nagent_memory_max = false\n",
        )
    )
    project = load_project_adapter(project_root)
    assert project.operation("check").command == ("true",)
    assert "ignores unknown fields" in capsys.readouterr().err


def test_retired_packet_table_is_an_explicit_unknown_table(project_root):
    descriptor = project_root / ".agentctl/project.toml"
    descriptor.write_text(descriptor.read_text() + "\n[packets]\nreview = false\n")
    with pytest.raises(ProjectConfigError, match="unknown tables: packets"):
        load_project_adapter(project_root)


@pytest.mark.parametrize(
    "value",
    ["wrong", {"lower": "x"}, {"SINNIX_HOST": "x"}, {"UPPER": 1}, {"UPPER": "\0"}],
)
def test_operation_environment_rejects_invalid_values(project_root, value):
    descriptor = project_root / ".agentctl/project.toml"
    # JSON inline tables are not TOML, so exercise the same parser directly.
    from agentctl.projects import _operation

    with pytest.raises(ProjectConfigError, match="operations.check.environment"):
        _operation(
            "check",
            {"description": "Check", "exec": ["check"], "environment": value},
            descriptor,
        )


def test_only_automatic_cargo_slots_are_local_to_a_nix_shell(tmp_path, monkeypatch):
    environment = ProjectEnvironment(
        kind="nix-develop",
        command=("nix", "develop", "--command"),
        inherit=("CARGO_TARGET_DIR",),
        unset=(),
    )
    cache = tmp_path / "cargo"
    monkeypatch.setenv("SINNIX_CARGO_CACHE_ROOT", str(cache))
    key = "a" * 32
    parent = cache / str(os.getuid())
    for custom in (
        "target",
        str(tmp_path / key / "target"),
        str(parent / "custom" / "target"),
        str(parent / key / "bench"),
    ):
        monkeypatch.setenv("CARGO_TARGET_DIR", custom)
        assert environment.values()["CARGO_TARGET_DIR"] == custom

    selected = str(parent / key / "target")
    monkeypatch.setenv("CARGO_TARGET_DIR", selected)
    moved = {"SINNIX_CARGO_CACHE_ROOT": str(tmp_path / "new-cache")}
    assert "CARGO_TARGET_DIR" not in environment.values(host_values=moved)
    direct = replace(environment, kind="direct", command=("env",))
    assert direct.values()["CARGO_TARGET_DIR"] == selected
    required = replace(environment, require=("CARGO_TARGET_DIR",))
    with pytest.raises(ProjectEnvironmentError, match="CARGO_TARGET_DIR"):
        required.values()
    declared = replace(required, declared=(("CARGO_TARGET_DIR", "project"),))
    assert declared.values()["CARGO_TARGET_DIR"] == "project"
    override = required.values(operation_values={"CARGO_TARGET_DIR": "target"})
    assert override["CARGO_TARGET_DIR"] == "target"


def test_operation_values_override_project_policy_and_satisfy_required_values():
    environment = ProjectEnvironment(
        kind="plain",
        command=("env",),
        inherit=(),
        unset=("TARGET",),
        declared=(("OTHER", "project"),),
        require=("TARGET",),
    )
    assert environment.values(
        operation_values={"TARGET": "operation", "OTHER": "override"}
    ) == {
        "PATH": os.environ.get("PATH", "/run/current-system/sw/bin"),
        "TARGET": "operation",
        "OTHER": "override",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def test_declared_rust_output_depends_on_snapshot_and_json(project_root):
    descriptor = project_root / ".agentctl/project.toml"
    descriptor.write_text(
        descriptor.read_text()
        + '\n[operations.package]\ndescription="Compile an executable"\nexec=["cargo","xtask","build"]\nartifact="rust-binary"\n'
    )
    with pytest.raises(ProjectConfigError, match="snapshot"):
        load_project_adapter(project_root)
    descriptor.write_text(descriptor.read_text() + 'source="snapshot"\nresult="json"\n')
    assert (
        load_project_adapter(project_root).operation("package").artifact
        == "rust-binary"
    )
