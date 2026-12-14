# Sinnix Shell

Shell assistance runs from ZLE in Kitty. The keys begin with **Ctrl-X**.
Type a request into the edit buffer, then choose an action.

| After Ctrl-X | Action                                                            |
| ------------ | ----------------------------------------------------------------- |
| Ctrl-A       | Ask for a Zsh proposal                                            |
| q            | Ask a question or follow up                                       |
| f            | Diagnose the exact previous execution, optionally with a question |
| r            | Ask for an editable repair proposal using that same execution     |
| l            | Recall related Polylogue session references                       |
| k            | Ask a native Codex thread                                         |
| b            | Ask a native Claude session                                       |
| Ctrl-P       | Inspect the current result and evidence in a Kitty overlay        |
| Ctrl-Y       | Insert the current proposal into the editable buffer              |
| Ctrl-G       | Dismiss the result or cancel the request                          |

Inspect or edit an inserted proposal before pressing Enter. Standard ZLE
undo restores the preceding edit buffer. Editing the input or leaving the
prompt invalidates pending proposals. Regular history suggestions and Alt-P
continue to use their existing keys.

`sinnix.services.shell-ai.enable` enables the feature in new Kitty shells.
`SINNIX_SHELL_AI_DISABLE=1` before shell startup disables it for an individual
shell. Turn off the service option and activate through the normal Sinnix
switch to remove the integration. Already running shells retain their loaded
widgets until they exit.

Explicit model requests use the configured OpenAI API credential and the
small Responses model. A strict result check, the provider's token count,
and Polylogue admission gate precede insertion. Codex and Claude use their
managed native sessions with tools disabled. Follow-ups in the same shell
can carry a bounded recent exchange. Native harness transcripts and the
assistant's event receipts stay with their owners.

Sinex diagnosis is bound to the exact execution UUID. It uses the managed
Sinex `sinnix-shell` NATS identity. Without that scoped declaration the shell
reports execution evidence as unavailable. Pending and excluded coverage
are shown separately. Sinex supplies bounded metadata about the command
and output. The shell rechecks the grant and the execution evidence before
remote token counting, inference, display, inspection and insertion.
A change withdraws the offer and leaves the buffer intact. The shell
excludes diagnosis and repair exchanges from later prompt history.
History recall shows local references. Check the native references for full
evidence and use the normal owner permissions to access it.
