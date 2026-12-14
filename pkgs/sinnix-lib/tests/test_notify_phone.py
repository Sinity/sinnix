import subprocess
from types import SimpleNamespace

from sinnix_lib.notify import notify_phone


def test_phone_sink_deduplicates_and_expires(tmp_path, monkeypatch):
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr("shutil.which", lambda _: "/synthetic/dispatcher")
    clock = [1000]
    monkeypatch.setattr("time.time", lambda: clock[0])
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert notify_phone("title", "body", key="alarm")
    assert not notify_phone("title", "changed", key="alarm")
    assert notify_phone("title", "body", key="other")
    clock[0] += 301
    assert notify_phone("title", "body", key="alarm")
    assert len(calls) == 3
    assert calls[0][0] == ["/synthetic/dispatcher", "notify", "title", "body"]
    assert calls[0][1]["timeout"] == 2


def test_phone_sink_timeout_is_silent_and_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr("shutil.which", lambda _: "/synthetic/dispatcher")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired(args, 2)

    monkeypatch.setattr(subprocess, "run", run)
    assert not notify_phone("title", "body", key="alarm")
    assert not notify_phone("title", "body", key="alarm")
    assert len(calls) == 1


def test_system_alarm_queues_as_session_owner(tmp_path, monkeypatch):
    from pathlib import Path

    from sinnix_lib import notify

    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr("shutil.which", lambda _: "/synthetic/dispatcher")
    monkeypatch.setattr(notify, "SETPRIV", "/synthetic/setpriv")
    monkeypatch.setattr(
        "pwd.getpwuid",
        lambda uid: SimpleNamespace(
            pw_uid=uid, pw_gid=123, pw_dir="/synthetic/home", pw_name="recipient"
        ),
    )
    monkeypatch.setenv("SINNIX_RUNTIME_DIR", str(tmp_path / "runtime"))
    users = tmp_path / "users"
    bus = users / "1000/bus"
    bus.parent.mkdir(parents=True)
    bus.touch()
    monkeypatch.setattr(Path, "is_socket", lambda path: path == bus)
    monkeypatch.setattr(notify, "USER_BUS_ROOT", users)
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs["env"]))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert notify_phone("title", "body", key="alarm")
    assert len(calls) == 1
    command, env = calls[0]
    assert command == [
        "/synthetic/setpriv",
        "--reuid=1000",
        "--regid=123",
        "--init-groups",
        "--",
        "/synthetic/dispatcher",
        "notify",
        "title",
        "body",
    ]
    assert env["HOME"] == "/synthetic/home"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={bus}"


def test_system_desktop_sink_uses_declared_paths_and_ignores_missing_bridge(
    tmp_path, monkeypatch
):
    from pathlib import Path

    from sinnix_lib import notify

    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(notify, "NOTIFY_SEND", "/synthetic/notify-send")
    monkeypatch.setattr(notify, "SETPRIV", "/synthetic/setpriv")
    monkeypatch.setattr(
        "pwd.getpwuid",
        lambda uid: SimpleNamespace(
            pw_uid=uid, pw_gid=123, pw_dir="/synthetic/home", pw_name="recipient"
        ),
    )
    bus = tmp_path / "1000/bus"
    bus.parent.mkdir()
    bus.touch()
    monkeypatch.setattr(Path, "is_socket", lambda path: path == bus)
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 2:
            raise FileNotFoundError(args[0])
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert notify.notify_desktop("title", "body", user_bus_root=tmp_path)
    assert not notify.notify_desktop("title", "body", user_bus_root=tmp_path)
    command, options = calls[0]
    assert command[:6] == [
        "/synthetic/setpriv",
        "--reuid=1000",
        "--regid=123",
        "--init-groups",
        "--",
        "/synthetic/notify-send",
    ]
    assert options["env"]["XDG_RUNTIME_DIR"] == str(bus.parent)
    assert options["timeout"] == 2
