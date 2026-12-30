"""Install only reviewed sections and fake all workstation data sources."""

import json
import os
import shutil
import sys
import tomllib
from pathlib import Path

c = json.loads(Path(sys.argv[1]).read_text())
cfg = Path.home() / ".config/noctalia"
cfg.mkdir(exist_ok=True)
settings = tomllib.loads(Path(c["settings"]).read_text())
shell = settings["shell"]
safe = {
    "shell": {k: shell[k] for k in ("font_family", "time_format")},
    "shell.panel": shell["panel"],
    "accessibility": settings["accessibility"],
    "bar.default": settings["bar"]["default"],
    "widget.sysmon": settings["widget"]["sysmon"],
    "location": {"auto_locate": False},
    "theme": {"mode": "dark"},
}
with (cfg / "config.toml").open("w") as out:
    for section, values in safe.items():
        print(f"[{section}]", file=out)
        for k, v in values.items():
            print(k, "=", json.dumps(v), file=out)
plugins = tomllib.loads(Path(c["plugins"]).read_text())["plugins"]
source = next(s for s in plugins["source"] if s["name"] == "sinity")
(cfg / "plugins.toml").write_text(
    '[plugins]\nauto_update="none"\nenabled=["sinity/sinnix-bar"]\n[[plugins.source]]\n'
    + "".join(f"{k}={json.dumps(v)}\n" for k, v in source.items())
)
plugin = Path(source["location"]).expanduser() / "sinnix-bar"
if not plugin.exists():
    shutil.copytree(c["bar"], plugin)
owners = []
states = ["Blocked by #41", "waiting for job 42", "idle", "working, no progress 9m"]
for i in range(24):
    state = states[i] if i < len(states) else "working"
    name = ["release", "metrics", "review", "design"][i] if i < 4 else f"worker-{i}"
    task = [
        "Publish after verification",
        "Measure cold start",
        "Review results",
        "Check small displays",
    ][i % 4]
    progress = (
        f"Atlas · codex · tool result {i + 1}m ago"
        if i < 3
        else "Atlas · last event unknown"
        if i == 3
        else "Atlas · claude · message 8s ago"
    )
    owners.append(
        {
            "id": f"owner:{name}:{40 + i}",
            "title": "metrics · #42 · atlas:test" if i == 1 else f"{name} · {state}",
            "assignment": f"atlas-{i}  {task}",
            "progress": progress,
            "subtitle": f"{progress} · {task}",
            "alert": i == 0,
            "state": state,
            "job": "job:42:atlas-42:1" if i == 1 else None,
            "waiting": "measurement #44 · 3m wait" if i == 1 else None,
        }
    )
jobs = [
    {
        "id": f"job:{i}:atlas-{i}:1",
        "title": f"#{i} · atlas:{op} · {phase}",
        "operation": f"#{i} · atlas:{op}",
        "phase": phase,
        "terminal": i < 42,
        "alert": i == 41,
        "recent_failure": i == 41,
        "progress": detail,
        "subtitle": f"attempt 1 · {detail}",
    }
    for i, op, phase, detail in [
        (43, "publish", "queued", "waiting for capacity · 1m ago"),
        (42, "test", "waiting", "measurement #44 · 3m wait"),
        (44, "measure", "running", "4m 03s elapsed · log updated 8s ago"),
        (41, "verify", "failed", "exit 1 · 6m ago"),
        (40, "build", "succeeded", "12m ago"),
    ]
]
# What is known of the logs of these sessions. The first task named no session.
logs = {
    2: ("captured", "Its whole stored history is kept.\nThe last log is from 14m ago."),
    3: (
        "partial",
        "A copy by Claude's client can lack messages without saying so.\n"
        "The session went on since.\nThe last log is from 2h ago.",
    ),
    4: ("missing", "It was not read yet."),
    5: ("missing", "Its client still follows the first turn."),
    6: ("captured", "Its whole stored history is kept.\nThe last log is from 40m ago."),
}
hosted = [
    {
        "id": f"cloud:cloud-{i:032x}",
        "provider": provider,
        "title": f"atlas · {name}",
        "level": level,
        "text": text,
        "age": f"{i * 7}m ago",
        "began": f"started {i}h ago",
        "facts": facts,
        "log": dict(zip(("state", "text"), logs[i], strict=True))
        if i in logs
        else None,
        "link": link and {"label": link, "url": "https://example.invalid/" + link},
        "open": shown,
        "mark": str(i),
    }
    for i, (provider, name, level, text, facts, link, shown) in enumerate(
        [
            (
                *("Claude", "no session known", "act"),
                "The provider may have this task. Look for its session there first.",
                *("client ended · turn unknown · no push seen", None, None),
            ),
            (
                *("Codex", "codex/parser", "act"),
                "The session waits for a person, for example for an approval.",
                *("client ended · turn blocked · no push seen", None, "codex resume"),
            ),
            (
                *("Claude", "claude/panel", "review", "New work is on GitHub."),
                "client ended · turn unknown · bbbbbbbbb pushed · PR 121 open · checks passing",
                *("PR 121", "https://example.invalid/session"),
            ),
            (
                *("Claude", "session …example", "unknown"),
                "Nothing new was pushed for a while. The session may still work, or wait for"
                " an approval or an answer that only its own page asks for.",
                *("client ended · turn unknown · nothing pushed", None, "claude"),
            ),
            (
                *("Codex", "codex/index", "working", "The turn runs."),
                *(
                    "client connected · turn running · no push seen",
                    None,
                    "codex resume",
                ),
            ),
            (
                *("Codex", "codex/usage", "settled", "The pull request was merged."),
                "client ended · turn completed · ccccccccc pushed · PR 120 merged",
                *("PR 120", "codex resume"),
            ),
        ],
        1,
    )
]
fixture = Path("/work/overview.json")
if not fixture.exists():
    fixture.write_text(
        json.dumps(
            {
                "time": "12:34",
                "resources": "1.8 GiB available   ·   stalled (10s)   CPU 12%   MEMORY 18.4%   IO 6%",
                "metrics": {
                    "MemAvailable": "1.8 GiB",
                    "MemTotal": "64 GiB",
                    "fast": "9.5 GiB",
                    "realm": "436 GiB",
                    "root": "85 GiB",
                    "cpu": 12,
                    "memory": 18.4,
                    "io": 6,
                },
                "runs": {
                    "running": 1,
                    "rows": [
                        {
                            "title": "sample-build",
                            "subtitle": "active/running · 52s elapsed · 830 MiB",
                            "invocation": "a" * 32,
                            "running": True,
                        },
                        {
                            "title": "sample-frozen",
                            "subtitle": "active/exited · success · status 0",
                            "invocation": "b" * 32,
                            "running": False,
                        },
                        # More than the panel shows at once.
                        *(
                            {
                                "title": f"sample-{name}",
                                "subtitle": "active/exited · success · status 0",
                                "invocation": "c" * 32,
                                "running": False,
                            }
                            for name in ("index", "report", "cleanup", "oldest")
                        ),
                    ],
                },
                "work": {
                    "owners": owners,
                    "working": 20,
                    "attention": 1,
                    "jobs": jobs,
                    "running": 1,
                    "queued": 2,
                    "failures": 1,
                    "omitted": 0,
                },
                "cloud": {
                    "rows": hosted,
                    "counts": {
                        level: sum(row["level"] == level for row in hosted)
                        for level in ("act", "review", "unknown", "working", "settled")
                    },
                    "omitted": {},
                    "unreadable": 0,
                },
                "usage": {
                    k: {
                        "windows": [{"remaining": n}],
                        "detail": f"7d · {n}% remaining\nObserved 12:30",
                    }
                    for k, n in [("codex", 4), ("claude", 83)]
                },
                "host": {
                    "summary": "1 failed unit",
                    "detail": "Synthetic dependency",
                    "alert": True,
                    "lines": ["user   example.service"],
                },
                "archive": {
                    "summary": "Caught up",
                    "detail": "0 awaiting search",
                    "alert": False,
                },
                "capture": {
                    "summary": "Capturing",
                    "detail": "0 pending",
                    "alert": False,
                },
            }
        )
    )
for name, body in {
    "kitty": 'echo "$@" > /work/selected',
    "hyprctl": "echo '[]'",
    "sinnix-overview": "(( $# == 0 )) || exit 1\ncat /work/overview.json",
    "sinnix-allowance": """echo '{"period":"Synthetic offline"}'""",
    "uwsm": "exit 1",
    "sinnix-chrome-control": "exit 1",
    "sinnix-chrome": "exit 1",
    "agentctl": 'echo "$@" > /work/selected',
    "sinnix-desktop-session": """[[ $* == "cloud --look" ]] || exec echo "$@" > /work/selected
sleep 2
echo '{"text": "3 looked at, 1 without an answer", "alert": true}'""",
}.items():
    path = Path("/bin") / name
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o700)
os.execvp("noctalia", ["noctalia"])
