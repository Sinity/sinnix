"""The exchange with an importer: the published examples and real exports.

`account` is a reader that knows only the rules written in
docs/hosted-session-exchange.md. The importer itself lives in another
repository, and both sides are held to the same example files.
"""

import json
import os
import random
import shutil
import stat
import threading
from itertools import pairwise
from pathlib import Path

import pytest
import test_cloud
import test_cloud_follow
from agentctl import cloud_export, cloud_receipts, exits
from test_cloud import CREATED, cloud, document, submit
from test_cloud_follow import (
    COMPLETED,
    NEW,
    QUEUED,
    SESSION,
    STARTED,
    THREAD,
    codex,
    refresh,
    send,
    trailer,
)

checkout, client = test_cloud.checkout, test_cloud.client
github, threads = test_cloud_follow.github, test_cloud_follow.threads

EXAMPLES = Path(os.environ["SINNIX_HOSTED_EXAMPLES"])
BASIC = (EXAMPLES / "hosted-session.jsonl").read_text().splitlines()
HARD = (EXAMPLES / "hosted-session-accounting.jsonl").read_text().splitlines()


# An uncertain submission is an open question and no second answer.
MISSING = (None, [], "uncertain")


def merge(known, found, path=""):
    """Fill what is missing and name every field with two different values."""
    for name, value in found.items():
        have = known.get(name)
        if name == "gaps":
            continue
        if isinstance(have, dict) and isinstance(value, dict) and name != "usage":
            yield from merge(have, value, f"{path}{name}.")
        elif have in MISSING:
            known[name] = have if value is None else value
        elif value not in MISSING and value != have:
            yield path + name


def account(lines, native=()):
    """What an importer may say after these lines and native records.

    A native record is (session, kind, id, whether it covers the whole turn, input
    tokens). Order and repetition of both must not matter.
    """
    stores, transcripts = {}, {}
    for text in sorted(set(lines)):
        row = json.loads(text)
        assert row["schema"] == cloud_export.SCHEMA
        key = row["provider"], row["session_id"], row["store"]
        held = stores.setdefault(key, [row])
        if row["revision"] > held[0]["revision"]:
            stores[key] = [row]
        elif row["revision"] == held[0]["revision"] and row not in held:
            held.append(row)
    for session, kind, name, whole, tokens in set(native):
        transcripts.setdefault(session, {})[kind, name] = (whole, tokens)
    sessions = {}
    for (_, session, _), rows in stores.items():
        entry = sessions.setdefault(session, {"turns": {}, "conflicts": set()})
        for row in rows:
            for turn in json.loads(json.dumps(row["turns"])):
                entry["conflicts"].update(
                    merge(entry["turns"].setdefault(turn["id"], {}), turn)
                )
        if len(rows) > 1:
            entry["conflicts"].add("revision")
    return {
        session: _count(entry, dict(transcripts.get(session, {})))
        for session, entry in sorted(sessions.items())
    }


def _count(entry, records):
    turns = sorted(
        entry["turns"].values(), key=lambda turn: turn["times"]["requested"]["at"]
    )
    conflicts, counted, totals = entry["conflicts"], {}, []
    for turn in turns:
        usage = turn["usage"] or {"scope": None, "counters": {}}
        own = usage["counters"].get("input_tokens")
        if usage["scope"] == "session_total":
            totals.append(usage["counters"])
        link = turn.get("provider_ref")
        whole, tokens = records.get(link and (link["kind"], link["id"]), (False, None))
        if whole:  # the same work, so the native count stands for both
            records.pop((link["kind"], link["id"]))
            counted[turn["id"][-3:]] = tokens
            if usage["scope"] == "turn" and tokens != own:
                conflicts.add("usage")
        elif usage["scope"] == "turn":
            counted[turn["id"][-3:]] = own
    for old, new in pairwise(totals):
        if any(new.get(name, 0) < value for name, value in old.items()):
            conflicts.add("total")
    return {
        "turns": len(turns),
        "counted": counted,
        "total": totals[-1] if totals and "total" not in conflicts else None,
        # May overlap with a turn, so it is shown and never added.
        "apart": sorted(tokens for _, tokens in records.values()),
        "conflicts": sorted(conflicts),
    }


def nothing(turns):
    return {"turns": turns, "counted": {}, "total": None, "apart": [], "conflicts": []}


def result(lines, native=()):
    """The same answer for every order and any number of repetitions."""
    expected = account(lines, native)
    for seed in range(30):
        mixed = random.Random(seed)
        many, records = [*lines, *lines], [*native, *native]
        mixed.shuffle(many)
        mixed.shuffle(records)
        assert account(many, records) == expected
    return expected


def test_the_published_example_reads_as_documented():
    found = result(BASIC)
    codex_1 = found.pop("019b8d99-6900-7000-8000-000000000001")
    assert codex_1["total"] == {
        "input_tokens": 30000,
        "cached_input_tokens": 24000,
        "cache_write_input_tokens": 1500,
        "output_tokens": 2000,
        "reasoning_output_tokens": 700,
    }
    # The follow-up is not booked with what the total grew by.
    assert (codex_1["turns"], codex_1["counted"]) == (2, {})
    assert found.pop("session_example0001") == {**nothing(4), "counted": {"008": 500}}
    assert found == {
        "019b8d99-6900-7000-8000-000000000002": nothing(1),
        "019b8d99-6900-7000-8000-000000000003": nothing(1),
        "019b8d99-6900-7000-8000-000000000004": nothing(0),
        "session_example0002": nothing(0),
    }


def test_the_hard_cases_are_never_guessed():
    found = {name[-2:]: entry for name, entry in result(HARD).items()}
    # A turn that only another store saw joins the others.
    assert found["11"]["counted"] == {"065": 1000, "066": 2000, "067": 4000}
    assert found["12"] == {**nothing(2), "conflicts": ["total"]}
    # The rest of a total belongs to no turn, also when one said nothing.
    assert found["13"]["total"]["input_tokens"] == 26000
    assert (found["13"]["turns"], found["13"]["counted"]) == (3, {})
    assert found["14"]["conflicts"] == ["outcome", "revision"]
    # A restored copy goes on as a new store, and no turn counts twice.
    assert found["15"] == {
        **nothing(3),
        "counted": {"06e": 500, "06f": 700, "070": 900},
    }


LINKED = "019b8d99-6900-7000-8000-000000000011"


@pytest.mark.parametrize(
    ("native", "counted", "apart", "conflicts"),
    [
        # The transcript says the same as the receipt: one of them counts.
        ([("turn", "example-turn-1", True, 1000)], 1000, [], []),
        ([("turn", "example-turn-1", True, 1100)], 1100, [], ["usage"]),
        # A link to one message of the turn is no proof of equal extent.
        ([("turn", "example-turn-1", False, 400)], 1000, [400], []),
        # The kind is part of the name.
        ([("message", "example-turn-1", True, 1000)], 1000, [1000], []),
        # Work without a link may be a turn that is counted already.
        ([("turn", "unknown", True, 2000)], 1000, [2000], []),
    ],
)
def test_receipts_and_a_native_transcript_never_count_the_same_work_twice(
    native, counted, apart, conflicts
):
    records = [(LINKED, *one) for one in native]
    entry = result(HARD, records)[LINKED]
    assert entry["counted"] == {"065": counted, "066": 2000, "067": 4000}
    assert (entry["apart"], entry["conflicts"]) == (apart, conflicts)


# ------------------------------------------------------------- real exports


def export(capsys, *argv, code=0):
    capsys.readouterr()
    assert cloud("export", *argv) == code
    return capsys.readouterr().out.splitlines()


def shape(value, path=""):
    """Every key in the document, with the lists taken apart."""
    if isinstance(value, dict):
        for name, inner in value.items():
            if path.endswith((".gaps", ".counters", ".included_in")):
                continue
            yield f"{path}.{name}"
            yield from shape(inner, f"{path}.{name}")
    elif isinstance(value, list):
        for inner in value:
            yield from shape(inner, path)


@pytest.fixture
def history(client, github, threads, capsys):
    """A Codex and a Claude session with later messages, looks and a push."""
    client(codex(STARTED, COMPLETED))
    submit(
        capsys, "codex", "--result-branch", "work", "--model", "m", "--effort", "high"
    )
    client(codex(STARTED))
    send(capsys, THREAD, "secret message")
    client(CREATED)
    submit(capsys, "claude")
    client(QUEUED)
    send(capsys, SESSION, "secret message")
    threads[THREAD] = ("idle", None, None)
    github.shows(
        branches={
            "work": {"head": NEW, "checks": "SUCCESS"},
            "claude/mine": {"head": NEW, "message": trailer()},
        }
    )
    refresh(capsys)


def test_an_export_has_the_published_shape_and_nothing_private(
    history, capsys, tmp_path
):
    lines = export(capsys)
    rows = {row["provider"]: row for row in map(json.loads, lines)}
    known = {path for line in BASIC + HARD for path in shape(json.loads(line))}
    for line in lines:
        row = json.loads(line)
        assert list(row)[0] == "schema"
        # Added after the examples were published, as the format allows.
        assert set(shape(row)) <= known | {".activity.turn"}
        for name in ("turns", "deliveries"):
            for one in row[name]:
                example = json.loads(HARD[0] if name == "turns" else BASIC[2])[name][0]
                assert list(one) == list(example)
        text = line.lower()
        for private in ("secret", str(tmp_path).lower(), "/home", "title", "http"):
            assert private not in text
    first, later = rows["codex"]["turns"]
    assert (first["outcome"], first["usage"]["scope"]) == ("completed", "turn")
    assert first["model"] == {"requested": "m", "observed": None}
    # The stream of the message was lost. The idle thread does not say how it went.
    assert (later["outcome"], later["gaps"]["outcome"]) == (None, "stream_lost")
    assert rows["codex"]["activity"]["state"] == "idle"
    assert rows["codex"]["created"] == {
        "at": "2026-01-05T10:00:00Z",
        "source": "session_id",
    }
    (branch,) = rows["codex"]["deliveries"]
    assert (branch["claimed_by"], branch["changed"]) == ("request", True)
    assert branch["checks"]["state"] == "passing"
    claude = rows["claude"]
    assert [one["kind"] for one in claude["turns"]] == ["task", "follow_up"]
    assert {one["gaps"]["usage"] for one in claude["turns"]} == {"not_reported"}
    assert claude["gaps"]["activity"] == "not_reported"
    # Who named the branch, and that nobody saw it before, are both said.
    assert claude["deliveries"][0]["claimed_by"] == "commit_trailer"
    assert claude["gaps"]["deliveries.before"] == "not_observed"
    # The reader of the examples takes it as it is.
    entry = result(lines)[THREAD]
    assert (entry["turns"], list(entry["counted"].values())) == (2, [1000])


def test_the_same_receipts_give_the_same_line_and_a_change_a_higher_revision(
    history, client, capsys, config
):
    before = export(capsys)
    assert export(capsys) == before
    # Looking at a list changes nothing.
    cloud("list")
    assert export(capsys) == before
    client(QUEUED)
    send(capsys, SESSION, "another")
    after = export(capsys)
    old, new = (
        {json.loads(one)["provider"]: json.loads(one) for one in lines}
        for lines in (before, after)
    )
    assert new["codex"] == old["codex"]
    assert new["claude"]["revision"] > old["claude"]["revision"]
    assert result(before + after) == result(after)
    (only,) = export(capsys, SESSION)
    assert only in after

    # A launcher that was killed never wrote its end. The export settles that
    # first, so that no revision ever stands for two states.
    receipt = new["codex"]["turns"][1]["id"]
    with cloud_receipts.exclusive(config, receipt):
        record = cloud_receipts.load(config, receipt)
        record["client"]["outcome"] = None
        record["turn"]["state"] = "running"
        cloud_receipts.save(config, record)
        running = json.loads(export(capsys, THREAD)[0])
    lost = json.loads(export(capsys, THREAD)[0])
    assert running["turns"][1]["gaps"]["outcome"] == "running"
    assert lost["turns"][1]["gaps"]["outcome"] == "stream_lost"
    assert lost["revision"] > running["revision"]


def stores(lines):
    return {json.loads(line)["store"] for line in lines}


def restore(backup, folder, *patterns):
    """Bring these files back and remove receipts that the backup lacks."""
    for path in folder.glob("cloud-*.json"):
        if not (backup / path.name).exists():
            path.unlink()
    for pattern in patterns:
        for path in backup.glob(pattern):
            (folder / path.name).write_bytes(path.read_bytes())


def test_a_copied_or_restored_directory_goes_on_as_a_new_store(
    history, client, capsys, config, tmp_path
):
    folder, backup = config.state_dir / "cloud", tmp_path / "backup"
    first = export(capsys)
    shutil.copytree(folder, backup)
    client(QUEUED)
    send(capsys, SESSION, "lost by the restore")
    lost = export(capsys)
    assert stores(first) == stores(lost)
    # The whole directory comes back from the backup.
    shutil.rmtree(folder)
    shutil.copytree(backup, folder)
    send(capsys, SESSION, "sent after the restore")
    restored = export(capsys)
    assert stores(restored).isdisjoint(stores(lost))
    entry = result([*first, *lost, *restored])[SESSION]
    assert (entry["turns"], entry["conflicts"]) == (4, [])
    # Turn IDs belong to the receipts and stay.
    ids = [
        [turn["id"] for turn in json.loads(one[0])["turns"]]
        for one in (first, restored)
    ]
    assert ids[0] == ids[1]


@pytest.mark.parametrize(
    "files",
    [
        # Only the receipts, by hand.
        ("cloud-*.json",),
        # A tool that skips a file which is equal in the backup.
        ("cloud-*.json", "store.json"),
    ],
)
def test_a_restore_that_leaves_some_files_alone_is_noticed(
    history, client, capsys, config, tmp_path, files
):
    folder, backup = config.state_dir / "cloud", tmp_path / "backup"
    first = export(capsys)
    shutil.copytree(folder, backup)
    client(QUEUED)
    send(capsys, SESSION, "lost by the restore")
    lost = export(capsys)
    restore(backup, folder, *files)
    # As many changes as before the restore, and other ones.
    send(capsys, SESSION, "sent after the restore")
    restored = export(capsys)
    assert stores(restored).isdisjoint(stores(lost))
    entry = result([*first, *lost, *restored])[SESSION]
    assert (entry["turns"], entry["conflicts"]) == (4, [])
    assert export(capsys) == restored


def test_as_many_changes_as_before_are_not_the_same_changes(history, capsys, config):
    receipt = json.loads(export(capsys, SESSION)[0])["turns"][0]["id"]
    path = config.state_dir / "cloud" / f"{receipt}.json"
    older = path.read_bytes()
    cloud_receipts.update(config, receipt, lambda record: None)
    before = export(capsys)
    path.write_bytes(older)
    cloud_receipts.update(config, receipt, lambda record: None)
    after = export(capsys)
    assert json.loads(before[1])["revision"] == json.loads(after[1])["revision"]
    assert stores(after).isdisjoint(stores(before))


def test_a_snapshot_that_was_put_back_needs_a_new_store_by_hand(
    history, client, capsys, config, tmp_path
):
    """Nothing in the directory shows it, so the operator says it."""
    folder, backup = config.state_dir / "cloud", tmp_path / "backup"
    export(capsys)
    shutil.copytree(folder, backup)
    client(QUEUED)
    send(capsys, SESSION, "lost by the rollback")
    lost = export(capsys)
    restore(backup, folder, "*.*")
    # Unlike any copy, a snapshot also brings the change time back.
    changed = (folder / "store.json").stat().st_ctime_ns
    (folder / "store.anchor").write_text(str(changed))
    send(capsys, SESSION, "sent after the rollback")
    forgotten = export(capsys)
    assert stores(forgotten) == stores(lost)
    assert result([*lost, *forgotten])[SESSION]["conflicts"] == ["revision"]
    named = export(capsys, "--new-store")
    assert stores(named).isdisjoint(stores(lost))
    entry = result([*lost, *named])[SESSION]
    assert (entry["turns"], entry["conflicts"]) == (4, [])
    assert export(capsys) == named


def test_exports_that_overlap_keep_the_name_of_the_store(
    history, client, capsys, config, monkeypatch
):
    before = export(capsys)
    read, later, waited = cloud_receipts.sessions, [], []

    def other():
        later.append(cloud_export.lines(config)[0])

    second = threading.Thread(target=other)

    def sessions(config):
        found = read(config)
        if not waited:
            # The first export has read. A receipt changes, and a second export
            # runs before the first has compared what it read.
            row = next(row for row in found[0] if row["provider"] == "claude")
            cloud_receipts.update(config, row["id"], lambda record: None)
            waited.append(second.start())
            second.join(1)
        return found

    with monkeypatch.context() as patched:
        patched.setattr(cloud_receipts, "sessions", sessions)
        early = cloud_export.lines(config)[0]
        second.join(30)
    after = export(capsys)
    assert stores([*before, *early, *later[0], *after]) == stores(before)
    assert after == later[0]


def test_an_unreadable_receipt_keeps_the_store_and_the_last_line(
    history, client, capsys, config
):
    before = export(capsys)
    rows = {row["provider"]: row for row in map(json.loads, before)}
    broken = (
        cloud_receipts.directory(config) / f"{rows['claude']['turns'][1]['id']}.json"
    )
    whole = broken.read_text()
    broken.write_text(whole[:50])
    # The session changes twice, as often as the lost receipt did, or more.
    first = rows["claude"]["turns"][0]["id"]
    for _ in range(json.loads(whole)["revision"]):
        cloud_receipts.update(config, first, lambda record: None)
        assert cloud("export") == exits.EXIT_REFUSED
        said = capsys.readouterr()
        # Without its second turn this line would replace the better one.
        assert said.out.splitlines() == [
            line for line in before if json.loads(line)["provider"] == "codex"
        ]
        assert broken.name in said.err and SESSION in said.err
    broken.write_text(whole)
    after = export(capsys)
    assert stores(after) == stores(before)
    assert result(before + after) == result(after)
    assert result(after)[SESSION]["turns"] == 2


def test_a_removed_receipt_starts_a_new_store_and_loses_no_history(
    history, capsys, config
):
    before = export(capsys)
    turn = json.loads(next(line for line in before if SESSION in line))["turns"][1]
    (config.state_dir / "cloud" / f"{turn['id']}.json").unlink()
    after = export(capsys)
    assert stores(after).isdisjoint(stores(before))
    assert result(after)[SESSION]["turns"] == 1
    assert result([*before, *after]) == result(before)
    assert export(capsys) == after


def test_a_new_store_can_answer_what_the_old_one_left_open(history, capsys, config):
    turns = {
        row["provider"]: row["turns"][1]["id"]
        for row in map(json.loads, export(capsys))
    }

    def say(submission):
        cloud_receipts.update(
            config,
            turns["claude"],
            lambda record: record.update(submission=submission),
        )
        return export(capsys)

    uncertain = say("uncertain")
    (config.state_dir / "cloud" / f"{turns['codex']}.json").unlink()
    accepted = say("submitted")
    assert stores(accepted).isdisjoint(stores(uncertain))
    entry = result([*uncertain, *accepted])[SESSION]
    assert (entry["turns"], entry["conflicts"]) == (2, [])


def test_a_session_that_was_adopted_before_its_launch_named_it_is_one(
    client, checkout, capsys, config
):
    """The operator took the ID from the web while the client was still silent."""
    assert cloud("adopt", "codex", THREAD, "fixture") == 0
    receipt = document(capsys)["id"]
    for _ in range(30):  # looked at many times
        cloud_receipts.update(config, receipt, lambda record: None)
    (adopted,) = export(capsys)
    client(codex(STARTED, COMPLETED))
    submit(capsys, "codex")
    (launched,) = export(capsys)
    old, new = json.loads(adopted), json.loads(launched)
    assert (old["origin"], new["origin"]) == ("adopted", "launched")
    assert new["revision"] > old["revision"] and new["as_of"] >= old["as_of"]
    assert stores([adopted]) == stores([launched])


def test_an_export_file_is_private_and_complete_or_says_what_is_missing(
    history, capsys, config, tmp_path
):
    path = tmp_path / "hosted.jsonl"
    path.write_text("older")
    assert export(capsys, "--output", str(path)) == []
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text().splitlines() == export(capsys)
    (config.state_dir / "cloud" / f"cloud-{'0' * 32}.json").write_text("{")
    assert cloud("export", "--output", str(path)) == exits.EXIT_REFUSED
    assert "Missing from the export" in capsys.readouterr().err
    assert len(path.read_text().splitlines()) == 2


def test_what_an_earlier_version_did_not_keep_is_named(history, capsys, config):
    """Receipts from before the fields that this export needs."""
    newer = {
        *("project", "launched_by", "client_version", "usage", "usage_gap", "looked"),
        *("activity", "acknowledged", "result_source", "submission_reason", "revision"),
        *("pull_request", "checks"),
    }
    for path in (config.state_dir / "cloud").glob("cloud-*.json"):
        record = json.loads(path.read_text())
        record = {name: value for name, value in record.items() if name not in newer}
        record["turn"].pop("started_at")
        record["client"].pop("heard_at")
        path.write_text(json.dumps(record))
    row = json.loads(export(capsys, THREAD)[0])
    first = row["turns"][0]
    assert first["gaps"] == {
        "provider_ref": "not_reported",
        "model.observed": "not_reported",
        "effort.observed": "not_reported",
        "times.started": "not_recorded",
        "launched_by": "not_recorded",
        "usage": "not_recorded",
    }
    assert row["gaps"] == {"project": "not_recorded", "activity": "not_observed"}
    assert row["deliveries"][0]["claimed_by"] == "request"
