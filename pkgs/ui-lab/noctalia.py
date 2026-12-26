"""Install only reviewed sections and fake all workstation data sources."""

import json
import os
from pathlib import Path
import shutil
import sys
import tomllib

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
owners = [
    dict(
        id=f"example-{i}",
        title=f"Owner {i}   ·   " + ("Blocked" if not i else "Working"),
        subtitle="Synthetic project",
        alert=not i,
    )
    for i in range(24)
]
fixture = Path("/work/overview.json")
if not fixture.exists():
    fixture.write_text(
        json.dumps(
            dict(
                time="12:34",
                resources="CPU 12%   ·   RAM 8 GiB",
                work=dict(
                    owners=owners, working=23, attention=1, jobs=[], running=0, queued=0
                ),
                usage={
                    k: dict(windows=[dict(remaining=n)], detail=f"{n}% remaining")
                    for k, n in [("codex", 4), ("claude", 83)]
                },
                host=dict(summary="Blocked", detail="Synthetic dependency", alert=True),
            )
        )
    )
for name, body in {
    "hyprctl": "echo '[]'",
    "sinnix-overview": "(( $# == 0 )) || exit 1\ncat /work/overview.json",
    "sinnix-allowance": """echo '{"period":"Synthetic offline"}'""",
    "uwsm": "exit 1",
    "sinnix-chrome-control": "exit 1",
    "sinnix-chrome": "exit 1",
    "sinnix-desktop-session": "exit 1",
}.items():
    path = Path("/bin") / name
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o700)
os.execvp("noctalia", ["noctalia"])
