"""Migration failures must not partially publish identity metadata."""

import json
import os
import shutil
import signal
import tempfile
from pathlib import Path

import pytest
from sinnix_fs import catalog as catalog_module
from test_catalog import assets, import_rows, invoke, observation


def prepare(tmp_path, catalog, moves, *options):
    manifest = tmp_path / "moves.json"
    receipt = tmp_path / "receipt.json"
    manifest.write_text(json.dumps(moves))
    result = invoke(
        catalog, "prepare-relocation", str(manifest), "--output", str(receipt), *options
    )
    return result, receipt


def fixture(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    (old / "entry").write_text("original")
    (old / "entry").chmod(0o644)
    catalog = tmp_path / "catalog.json"
    rows = [observation(old, kind="collection"), observation(old / "entry")]
    assert import_rows(catalog, rows).returncode == 0
    new = tmp_path / "new"
    return old, new, catalog, [{"source": str(old), "destination": str(new)}]


def test_descendant_relocation_preserves_ids_evidence_and_reverses(tmp_path):
    old, new, catalog, moves = fixture(tmp_path)
    original = assets(catalog)
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode == 0, result.stderr
    old.rename(new)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    for before, after in zip(original, assets(catalog), strict=False):
        assert after["id"] == before["id"]
        assert after["inspections"] == before["inspections"]
        assert after["previous_paths"] == [before["current_path"]]
    resolved = invoke(catalog, "resolve", str(old / "entry"))
    assert resolved.returncode == 0 and resolved.stdout.strip() == str(new / "entry")
    # Reversal uses the same identity checks and appends history, not a reset.
    receipt.unlink()
    result, receipt = prepare(
        tmp_path, catalog, [{"source": str(new), "destination": str(old)}]
    )
    assert result.returncode == 0
    new.rename(old)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    assert assets(catalog)[1]["current_path"] == str(old / "entry")


def test_stale_catalog_and_changed_payload_leave_metadata_intact(tmp_path):
    old, new, catalog, moves = fixture(tmp_path)
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode == 0
    old.rename(new)
    (new / "entry").write_text("changed output")
    before = catalog.read_bytes()
    result = invoke(catalog, "relocate-batch", str(receipt))
    assert result.returncode != 0 and "identity mismatch" in result.stderr
    assert catalog.read_bytes() == before
    catalog.write_bytes(before + b"\n")
    changed = catalog.read_bytes()
    result = invoke(catalog, "relocate-batch", str(receipt))
    assert result.returncode != 0 and "stale catalog digest" in result.stderr
    assert catalog.read_bytes() == changed


def test_collision_and_partial_external_rename_are_refused(tmp_path):
    old, new, catalog, moves = fixture(tmp_path)
    other = tmp_path / "other"
    other.write_text("other")
    assert import_rows(catalog, [observation(other)]).returncode == 0
    result, receipt = prepare(
        tmp_path,
        catalog,
        [*moves, {"source": str(other), "destination": str(new / "entry")}],
    )
    assert result.returncode != 0 and "collide" in result.stderr
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode == 0
    before = catalog.read_bytes()
    result = invoke(catalog, "relocate-batch", str(receipt))
    assert result.returncode != 0 and "old address still exists" in result.stderr
    assert catalog.read_bytes() == before


def test_existing_drift_is_explicit_retained_history_not_hash_certification(tmp_path):
    old, new, catalog, moves = fixture(tmp_path)
    value = json.loads(catalog.read_text())
    value["assets"][1]["identity"]["inode"] = -1
    value["assets"][1]["identity"]["sha256"] = "ab" * 32
    catalog.write_text(json.dumps(value))
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode != 0 and "existing identity drift" in result.stderr
    result, receipt = prepare(tmp_path, catalog, moves, "--record-existing-drift")
    assert result.returncode == 0
    old.rename(new)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    moved = assets(catalog)[1]
    assert "sha256" not in moved["identity"]
    assert moved["relocations"][0]["prior_catalog_identity"]["sha256"] == "ab" * 32
    assert moved["relocations"][0]["prior_identity_matches"] is False


def test_reused_historical_address_requires_explicit_asset_identity(tmp_path):
    old, new, catalog, moves = fixture(tmp_path)
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode == 0
    old.rename(new)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    old.mkdir()
    (old / "entry").write_text("different")
    assert import_rows(catalog, [observation(old / "entry")]).returncode == 0
    assert invoke(catalog, "resolve", str(old / "entry")).returncode != 0
    original_id = assets(catalog)[1]["id"]
    result = invoke(catalog, "resolve", str(old / "entry"), "--id", original_id)
    assert result.returncode == 0 and result.stdout.strip() == str(new / "entry")


def test_original_address_can_become_a_new_parent_container(tmp_path):
    old, _, catalog, _ = fixture(tmp_path)
    new = old / "repo"
    result, receipt = prepare(
        tmp_path, catalog, [{"source": str(old), "destination": str(new)}]
    )
    assert result.returncode == 0
    temporary = tmp_path / "staged"
    old.rename(temporary)
    old.mkdir()
    temporary.rename(new)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    assert invoke(catalog, "resolve", str(old / "entry")).stdout.strip() == str(
        new / "entry"
    )


def test_unavailable_history_remains_unavailable_without_inventing_continuity(tmp_path):
    old, new, catalog, moves = fixture(tmp_path)
    original = assets(catalog)[1]
    observe_location(tmp_path, catalog, original["id"], "metadata", old / "entry")
    reviewed = assets(catalog)[1]
    (old / "entry").unlink()
    result, receipt = prepare(tmp_path, catalog, moves, "--retain-unavailable")
    assert result.returncode == 0
    old.rename(new)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    missing = assets(catalog)[1]
    assert missing["current_path"] == original["current_path"]
    assert missing["identity"] == original["identity"]
    assert missing["location_status"] == "unavailable"
    assert missing["current_location"] == missing["location_observations"][-1]
    assert missing["current_location"]["status"] == "unavailable"
    assert missing["location_observations"][:-1] == reviewed["location_observations"]
    assert invoke(catalog, "resolve", str(old / "entry")).returncode != 0


def observe_location(tmp_path, catalog, asset_id, action, source=None):
    import hashlib
    import runpy
    from pathlib import Path

    row = {
        "id": asset_id,
        "action": action,
        "actor": "synthetic-test",
        "basis": "reviewed fixture location",
        "reason": "location transition",
    }
    if source is not None:
        script = Path(__import__("sinnix_fs.catalog", fromlist=["__file__"]).__file__)
        row["expected_identity"] = runpy.run_path(str(script))["identity"](source)
    path = tmp_path / "location-observations.json"
    path.write_text(json.dumps([row]))
    digest = hashlib.sha256(catalog.read_bytes()).hexdigest()
    result = invoke(catalog, "observe", str(path), "--expected-sha256", digest)
    assert result.returncode == 0, result.stderr


def test_single_relocation_replaces_unavailable_location_with_verified_destination(
    tmp_path,
):
    old, new, catalog, _ = fixture(tmp_path)
    original = assets(catalog)[1]
    destination = tmp_path / "moved-entry"
    (old / "entry").rename(destination)
    observe_location(tmp_path, catalog, original["id"], "unavailable")
    missing = assets(catalog)[1]
    result = invoke(catalog, "relocate", original["id"], str(destination))
    assert result.returncode == 0, result.stderr
    current = assets(catalog)[1]
    assert current["location_status"] == "available"
    assert current["current_location"]["path"] == str(destination)
    assert current["current_location"] == current["location_observations"][-1]
    assert current["current_location"]["content_continuity"] == "unverified"
    assert current["location_observations"][:-1] == missing["location_observations"]
    assert current["inspections"] == original["inspections"]
    result = invoke(catalog, "resolve", str(old / "entry"))
    assert result.returncode == 0 and result.stdout.strip() == str(destination)


def test_batch_relocation_advances_stale_location_metadata_after_reviewed_drift(
    tmp_path,
):
    old, new, catalog, moves = fixture(tmp_path)
    original = assets(catalog)[1]
    observe_location(tmp_path, catalog, original["id"], "metadata", old / "entry")
    before = assets(catalog)[1]
    (old / "entry").chmod(0o600)
    result, receipt = prepare(tmp_path, catalog, moves, "--record-existing-drift")
    assert result.returncode == 0, result.stderr
    old.rename(new)
    result = invoke(catalog, "relocate-batch", str(receipt))
    assert result.returncode == 0, result.stderr
    current = assets(catalog)[1]
    assert current["current_location"]["path"] == str(new / "entry")
    assert current["current_location"]["identity"]["mode"] == 0o600
    assert current["location_observations"][:-1] == before["location_observations"]
    assert current["relocations"][-1]["prior_catalog_identity"] == original["identity"]
    assert invoke(catalog, "validate").returncode == 0
    assert invoke(catalog, "audit").returncode == 0


def test_relocation_uses_last_reviewed_identity_when_latest_observation_is_missing(
    tmp_path,
):
    old, _, catalog, _ = fixture(tmp_path)
    import hashlib

    value = json.loads(catalog.read_text())
    value["assets"][1]["identity"]["sha256"] = hashlib.sha256(
        (old / "entry").read_bytes()
    ).hexdigest()
    catalog.write_text(json.dumps(value))
    original = assets(catalog)[1]
    (old / "entry").chmod(0o600)
    observe_location(tmp_path, catalog, original["id"], "metadata", old / "entry")
    destination = tmp_path / "moved-entry"
    (old / "entry").rename(destination)
    observe_location(tmp_path, catalog, original["id"], "unavailable")
    result = invoke(catalog, "relocate", original["id"], str(destination))
    assert result.returncode == 0, result.stderr
    current = assets(catalog)[1]
    assert current["relocations"][-1]["prior_catalog_identity"] == original["identity"]
    assert current["current_location"]["identity"]["mode"] == 0o600
    assert "sha256" not in current["identity"]
    assert current["current_location"]["content_continuity"] == "unverified"
    assert invoke(catalog, "validate").returncode == 0


def test_batch_preparation_uses_metadata_already_reviewed_in_catalog(tmp_path):
    old, new, catalog, moves = fixture(tmp_path)
    original = assets(catalog)[1]
    (old / "entry").chmod(0o600)
    observe_location(tmp_path, catalog, original["id"], "metadata", old / "entry")
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode == 0, result.stderr
    old.rename(new)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    assert (
        assets(catalog)[1]["relocations"][-1]["prior_catalog_identity"]
        == original["identity"]
    )


def test_single_relocation_refuses_a_dangling_link_at_the_old_address(tmp_path):
    old, _, catalog, _ = fixture(tmp_path)
    original = assets(catalog)[1]
    destination = tmp_path / "moved-entry"
    (old / "entry").rename(destination)
    (old / "entry").symlink_to(tmp_path / "absent-target")
    before = catalog.read_bytes()
    result = invoke(catalog, "relocate", original["id"], str(destination))
    assert result.returncode != 0 and "old path still exists" in result.stderr
    assert catalog.read_bytes() == before


def test_root_prefix_preparation_and_historical_cli_lookup(tmp_path):
    old, new, catalog, _ = fixture(tmp_path)
    result, receipt = prepare(
        tmp_path, catalog, [{"source": "/", "destination": str(new)}]
    )
    assert result.returncode == 0, result.stderr
    value = json.loads(receipt.read_text())
    for row in value["assets"]:
        assert row["destination"] == str(new / row["source"].lstrip("/"))
    value = json.loads(catalog.read_text())
    value["assets"][0]["previous_paths"] = ["/"]
    catalog.write_text(json.dumps(value))
    result = invoke(catalog, "resolve", "/child", "--id", value["assets"][0]["id"])
    assert result.returncode == 0 and result.stdout.strip() == str(old / "child")


def test_import_refuses_addresses_the_history_resolver_cannot_use(tmp_path):
    source = tmp_path / "fixture"
    source.write_text("neutral fixture")
    (tmp_path / "child").mkdir()
    addresses = [
        str(tmp_path) + "/child/../fixture",
        str(tmp_path) + "/./fixture",
        str(tmp_path) + "//fixture",
    ]
    for address in addresses:
        catalog = tmp_path / "catalog.json"
        result = import_rows(catalog, [observation(source, current_path=address)])
        assert result.returncode != 0 and "normalized" in result.stderr
        assert not catalog.exists()
        assert source.read_text() == "neutral fixture"


def test_invalid_former_address_refuses_the_whole_import(tmp_path):
    first = tmp_path / "first"
    first.write_text("neutral first")
    second = tmp_path / "second"
    second.write_text("neutral second")
    catalog = tmp_path / "catalog.json"
    assert import_rows(catalog, [observation(first)]).returncode == 0
    before = catalog.read_bytes()
    invalid = str(tmp_path) + "/old/../second"
    result = import_rows(catalog, [observation(second, previous_paths=[invalid])])
    assert result.returncode != 0 and "normalized" in result.stderr
    assert catalog.read_bytes() == before


def test_import_rejects_an_unsupported_control_character_address(tmp_path):
    source = tmp_path / "fixture\n"
    source.write_text("neutral fixture")
    catalog = tmp_path / "catalog.json"
    result = import_rows(catalog, [observation(source)])
    assert result.returncode != 0 and "control characters" in result.stderr
    assert not catalog.exists()
    assert source.read_text() == "neutral fixture"


def deny_entry(monkeypatch, denied):
    from pathlib import Path

    original = Path.lstat

    def lstat(path, *args, **kwargs):
        if path == denied:
            raise PermissionError("synthetic parent access denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)


def test_single_relocation_refuses_unknown_old_address_without_write(
    tmp_path, monkeypatch
):
    import runpy
    from types import SimpleNamespace

    import pytest
    from test_catalog import SCRIPT

    old = tmp_path / "original.txt"
    old.write_text("neutral payload")
    catalog = tmp_path / "catalog.json"
    assert import_rows(catalog, [observation(old)]).returncode == 0
    asset = assets(catalog)[0]
    before = catalog.read_bytes()
    new = tmp_path / "renamed.txt"
    old.rename(new)
    module = runpy.run_path(str(SCRIPT))
    deny_entry(monkeypatch, old)
    with pytest.raises(module["CatalogError"], match="cannot establish path presence"):
        module["cmd_relocate"](
            SimpleNamespace(catalog=str(catalog), id=asset["id"], new_path=str(new))
        )
    assert catalog.read_bytes() == before
    assert new.read_text() == "neutral payload"


def test_prepare_cannot_turn_denied_source_into_unavailable_exception(
    tmp_path, monkeypatch
):
    import runpy
    from types import SimpleNamespace

    import pytest
    from test_catalog import SCRIPT

    old, new, catalog, moves = fixture(tmp_path)
    manifest = tmp_path / "moves.json"
    manifest.write_text(json.dumps(moves))
    receipt = tmp_path / "receipt.json"
    before = catalog.read_bytes()
    module = runpy.run_path(str(SCRIPT))
    deny_entry(monkeypatch, old)
    with pytest.raises(module["CatalogError"], match="cannot establish path presence"):
        module["cmd_prepare_relocation"](
            SimpleNamespace(
                catalog=str(catalog),
                moves=str(manifest),
                output=str(receipt),
                retain_unavailable=True,
                record_existing_drift=False,
            )
        )
    assert catalog.read_bytes() == before
    assert not receipt.exists()


def test_batch_relocation_refuses_unknown_old_address_without_partial_publish(
    tmp_path, monkeypatch
):
    import runpy
    from types import SimpleNamespace

    import pytest
    from test_catalog import SCRIPT

    old, new, catalog, moves = fixture(tmp_path)
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode == 0
    before = catalog.read_bytes()
    old.rename(new)
    module = runpy.run_path(str(SCRIPT))
    deny_entry(monkeypatch, old)
    with pytest.raises(module["CatalogError"], match="cannot establish path presence"):
        module["cmd_relocate_batch"](
            SimpleNamespace(catalog=str(catalog), receipt=str(receipt))
        )
    assert catalog.read_bytes() == before


def test_prepare_preserves_existing_dangling_receipt_pointer(tmp_path):
    old, new, catalog, moves = fixture(tmp_path)
    receipt = tmp_path / "receipt.json"
    receipt.symlink_to("retained-unavailable-receipt.json")
    before = catalog.read_bytes()
    result, _ = prepare(tmp_path, catalog, moves)
    assert result.returncode != 0 and "refusing to overwrite" in result.stderr
    assert (
        receipt.is_symlink()
        and str(receipt.readlink()) == "retained-unavailable-receipt.json"
    )
    assert catalog.read_bytes() == before


def test_uncatalogued_move_enrolls_only_after_identity_verified(tmp_path):
    catalog = tmp_path / "catalog.json"
    other = tmp_path / "unrelated.txt"
    other.write_text("other")
    assert import_rows(catalog, [observation(other)]).returncode == 0
    old = tmp_path / "unregistered note.md"
    old.write_text("original")
    new = tmp_path / "renamed-note.md"
    before = catalog.read_bytes()
    result, receipt = prepare(
        tmp_path, catalog, [{"source": str(old), "destination": str(new)}]
    )
    assert result.returncode == 0, result.stderr
    assert catalog.read_bytes() == before
    prepared = json.loads(receipt.read_text())
    assert len(prepared["new_assets"]) == 1
    assert prepared["new_assets"][0]["coverage"]["status"] == "metadata_only"
    # A receipt cannot publish a rename which has not happened.
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode != 0
    assert catalog.read_bytes() == before
    old.rename(new)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    enrolled = next(a for a in assets(catalog) if a["current_path"] == str(new))
    assert enrolled["previous_paths"] == [str(old)]
    assert enrolled["current_location"]["content_continuity"] == "unverified"
    result = invoke(catalog, "resolve", str(old))
    assert result.returncode == 0 and result.stdout.strip() == str(new)


def test_uncatalogued_directory_move_resolves_descendant(tmp_path):
    catalog = tmp_path / "catalog.json"
    other = tmp_path / "unrelated.txt"
    other.write_text("other")
    assert import_rows(catalog, [observation(other)]).returncode == 0
    old = tmp_path / "unregistered"
    old.mkdir()
    (old / "child").write_text("evidence")
    new = tmp_path / "renamed"
    result, receipt = prepare(
        tmp_path, catalog, [{"source": str(old), "destination": str(new)}]
    )
    assert result.returncode == 0, result.stderr
    old.rename(new)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    result = invoke(catalog, "resolve", str(old / "child"))
    assert result.returncode == 0 and result.stdout.strip() == str(new / "child")


def test_replaying_an_applied_receipt_changes_nothing(tmp_path):
    old, new, catalog, moves = fixture(tmp_path)
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode == 0, result.stderr
    old.rename(new)
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    applied = catalog.read_bytes()
    result = invoke(catalog, "relocate-batch", str(receipt))
    assert result.returncode != 0 and "stale catalog digest" in result.stderr
    assert catalog.read_bytes() == applied


@pytest.mark.parametrize("occupant", ["another file", "link to another file"])
def test_destination_that_is_another_object_is_refused(tmp_path, occupant):
    old = tmp_path / "entry"
    old.write_text("original")
    catalog = tmp_path / "catalog.json"
    assert import_rows(catalog, [observation(old)]).returncode == 0
    new = tmp_path / "new"
    result, receipt = prepare(
        tmp_path, catalog, [{"source": str(old), "destination": str(new)}]
    )
    assert result.returncode == 0, result.stderr
    old.rename(tmp_path / "elsewhere")
    impostor = new if occupant == "another file" else tmp_path / "impostor"
    impostor.write_text("original")
    if impostor != new:
        new.symlink_to(impostor)
    before = catalog.read_bytes()
    result = invoke(catalog, "relocate-batch", str(receipt))
    assert result.returncode != 0 and "identity mismatch" in result.stderr
    assert catalog.read_bytes() == before


def test_destination_linking_to_the_same_object_is_recorded(tmp_path):
    # The catalog records an address that reaches the object. Skwir's move
    # refuses a link, because it would rename the link and not the file.
    old, new, catalog, moves = fixture(tmp_path)
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode == 0, result.stderr
    old.rename(tmp_path / "elsewhere")
    new.symlink_to(tmp_path / "elsewhere")
    assert invoke(catalog, "relocate-batch", str(receipt)).returncode == 0
    assert assets(catalog)[1]["current_path"] == str(new / "entry")


def test_copy_on_another_filesystem_is_not_the_same_object(tmp_path):
    shm = Path("/dev/shm")
    if not shm.is_dir() or shm.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("needs a second filesystem")
    old = tmp_path / "entry"
    old.write_text("original")
    catalog = tmp_path / "catalog.json"
    assert import_rows(catalog, [observation(old)]).returncode == 0
    with tempfile.TemporaryDirectory(dir=shm) as away:
        new = Path(away) / "entry"
        result, receipt = prepare(
            tmp_path, catalog, [{"source": str(old), "destination": str(new)}]
        )
        assert result.returncode == 0, result.stderr
        shutil.copy2(old, new)
        old.unlink()
        before = catalog.read_bytes()
        result = invoke(catalog, "relocate-batch", str(receipt))
        assert result.returncode != 0 and "identity mismatch" in result.stderr
        assert catalog.read_bytes() == before


@pytest.mark.parametrize("published", [False, True])
def test_killed_while_the_catalog_is_written(tmp_path, published):
    old, new, catalog, moves = fixture(tmp_path)
    result, receipt = prepare(tmp_path, catalog, moves)
    assert result.returncode == 0, result.stderr
    old.rename(new)
    before = catalog.read_bytes()
    child = os.fork()
    if child == 0:
        try:
            replace = os.replace

            def die(*args, **kwargs):
                if published:
                    replace(*args, **kwargs)
                os.kill(os.getpid(), signal.SIGKILL)

            os.replace = die
            catalog_module.main(
                ["--catalog", str(catalog), "relocate-batch", str(receipt)]
            )
        finally:
            os._exit(1)
    assert os.WTERMSIG(os.waitpid(child, 0)[1]) == signal.SIGKILL
    result = invoke(catalog, "relocate-batch", str(receipt))
    if published:
        assert result.returncode != 0 and "stale catalog digest" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert catalog.read_bytes() != before
    moved = assets(catalog)[1]
    assert moved["current_path"] == str(new / "entry")
    assert moved["previous_paths"] == [str(old / "entry")]
    assert len(moved["relocations"]) == 1
