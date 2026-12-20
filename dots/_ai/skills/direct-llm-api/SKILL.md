---
name: direct-llm-api
description: Make ad-hoc direct OpenAI Responses, Anthropic Messages, or OpenAI Decisions API calls, including structured output and batches of independent questions over shared input.
---

# Direct LLM API

Use `sinnix-llm <responses|messages|decisions|router-decisions> [request.json|-]` for a
single synchronous native API request. With no file argument it reads stdin.
Use the executable at [scripts/sinnix-llm](scripts/sinnix-llm) in this skill
if the command is outside your PATH. Pass `--model ID` to override the JSON
model. Provider JSON goes to stdout, including HTTP error bodies. Capture
location, call ID, HTTP status and retry notices go to stderr.

Invoking the command opts into metered API use. OpenAI uses
`OPENAI_API_KEY`. Claude reads the declared Agenix key on each invocation
so a rotation reaches existing sessions, falling back to
`ANTHROPIC_API_KEY_MANUAL` on machines without that file. OpenRouter uses
`OPENROUTER_API_KEY` and a separate balance. Its `router-decisions` command
expects `state` and a keyed `questions` object with `criteria` for choices.
See [OpenRouter Decisions](https://openrouter.ai/docs/guides/features/decisions).
Never silently reroute between providers.
The OpenAI command reads the declared Agenix provider key if a local profile
has replaced the OpenAI base URL. In a shell without the login variables,
load the declared credential into the command environment only, for example
`ANTHROPIC_API_KEY_MANUAL="$(cat /run/agenix/anthropic-api-key)" sinnix-llm messages request.json`.
The OpenAI equivalent uses `OPENAI_API_KEY` and `/run/agenix/openai-api-key`.
Keep auth out of payloads, arguments and logs. Send only input authorized
for the provider and budget. Treat allowance and model access as account-specific.

## Examples

```sh
sinnix-llm responses <<'JSON'
{"model":"gpt-6-luna","input":"Reply with the word blue.","reasoning":{"effort":"none"},"max_output_tokens":32}
JSON

sinnix-llm messages <<'JSON'
{"model":"claude-haiku-5-5","max_tokens":32,"messages":[{"role":"user","content":"Reply with the word blue."}]}
JSON

sinnix-llm decisions <<'JSON'
{
  "model": "gpt-6-luna",
  "input": "The label says: blue glass bottle.",
  "questions": [
    {"type":"predicate","name":"blue","instructions":"Is the bottle blue?"},
    {"type":"predicate","name":"glass","instructions":"Is it made of glass?"}
  ]
}
JSON
```

For Decisions, send independent questions together over the same `input`.
Use unique question names to match `answers` to questions, and handle
refusals. OpenAI currently documents up to 400 questions and supports
predicate, choice and score answers. See the [Decisions guide](https://developers.openai.com/api/docs/guides/decisions)
for option and score shapes, shared inputs and cache controls.

For Responses JSON Schema use `text.format` with
`{"type":"json_schema","name":"result","strict":true,"schema":{...}}`.
For Messages use `output_config.format` with
`{"type":"json_schema","schema":{...}}`. Check the provider's status or stop
reason, refusals, and content before consuming generated JSON. Read the
provider's `usage` object for token counts when present. See
[OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=responses)
and [Anthropic structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs).

Exit 0 means an HTTP 2xx response was fully read. Other HTTP statuses and
transport failures exit nonzero. By default the command sends once.
`--retries 1` opts into retrying HTTP 429, 503 and 529, honoring
`Retry-After` up to 60 seconds. Up to three extra attempts are allowed.
A repeat can incur charges. Check the prior capture before retrying a
transport failure. Responses defaults to `store: false`.

## Runs

Related calls, such as one batch over many inputs, share a run identifier:
set `SINNIX_LLM_RUN` once in the script that makes them, or pass `--run ID`
per call. Pick a name that says what the batch is and is unique to it. A
call without a run stands alone. When the caller is a Claude Code or Codex
session (`CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`), each record names it,
so the run is listed under that session's work.

## Read the capture

The command owns its capture directory, `$SINNIX_LLM_CAPTURE_DIR` (the host
sets it to `/realm/activity/shared/direct-llm-api/`, also the default).
Open the UTC daily `direct-llm-api-YYYYMMDD.jsonl` files and select
`.payload.call_id` and `.payload.attempt`; `.payload.run` and
`.payload.caller` are present when known. Each attempt records the
serialized request before sending, then the HTTP status, selected
content/request-ID/rate-limit headers and complete or partial response
body as observed by the client. Bodies are kept as UTF-8 strings or base64
for binary bytes. Auth headers are excluded. If a configured key is
reflected in the response, the tool redacts it and marks the record.

A request with no result means the outcome is unknown, for example after
process termination. A result marks whether the body was read completely,
partially, or no HTTP result was obtained. The records capture calls made
through this executable. Streaming, asynchronous results, and remote
internal model state are outside that capture. Payloads can contain private
inputs and outputs. Keep the capture directory private.

Polylogue reads the capture directory from the same variable as its
`direct-llm-api` origin: a run is one session whose turns are its calls,
searchable and priced like any other session (`origin:direct-llm-api`).
Polylogue's Datasette `llm` origin covers calls made and logged by that
separate CLI.
