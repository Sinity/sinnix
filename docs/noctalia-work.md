# Native Work rows

The Work launcher lets the operator return to a terminal, a hosted
conversation or a specific attempt of a queued job. Typing filters one
inventory request at a time. Missing readers and omitted jobs must be
visible. A conversation is a destination. Its remote activity is unknown.

Selecting a row must revalidate its identity before focusing it. Terminal
identity includes the boot, process start, socket and Kitty window. A
conversation belongs to one browser incarnation, page and exact URL.
A restart, navigation or reused window number must never retarget an old
selection by title or working directory. If the destination is stale, tell
the operator and require a fresh selection. A process can still exit between
validation and focus.

Job logs belong to one task, launch and attempt. The launcher must never
substitute a retry or take ownership of a job. Dismissing it leaves jobs
running. Work leaves existing keyboard shortcuts and personal capture alone.
