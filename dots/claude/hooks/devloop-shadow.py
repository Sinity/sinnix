#!/usr/bin/env -S python3 -I
"""Stop hook: record local judgments of the failed checks this turn followed.

Runs asynchronously beside the session. It passes the harness's event to
`agentctl devloop judge shadow`, which reads at most the end of this session's
transcript, and only when the index holds a failed check with no judgment yet.
It sends nothing, prints nothing and changes nothing the agent sees.

Fails open: a missing command, an error or a timeout leaves no trace here.
"""

import subprocess
import sys


def main():
    try:
        subprocess.run(
            ["agentctl", "devloop", "judge", "shadow"],
            input=sys.stdin.buffer.read(1 << 20),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
    except OSError, subprocess.SubprocessError:
        pass


if __name__ == "__main__":
    main()
