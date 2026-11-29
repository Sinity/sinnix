---
name: direct-llm-api
description: Make ad-hoc direct OpenAI Responses, Anthropic Messages, or OpenAI Decisions API calls, including structured output and batches of independent questions over shared input.
---

# Direct LLM API

Use `sinnix-llm <responses|messages|decisions> [request.json|-]` for a
single synchronous native API request. With no file argument it reads stdin.
Use the executable at [scripts/sinnix-llm](scripts/sinnix-llm) in this skill
if the command is outside your PATH. Pass `--model ID` to override the JSON
model. Provider JSON goes to stdout, including HTTP error bodies. Capture
location, call ID, HTTP status and retry notices go to stderr.

Invoking the command opts into metered API use. Use the host's
`OPENAI_API_KEY` or `ANTHROPIC_API_KEY_MANUAL` for the respective provider.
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

## Read the capture

The command owns `/realm/activity/shared/direct-llm-api/`.
Open the UTC daily `direct-llm-api-YYYYMMDD.jsonl` files and select
`.payload.call_id` and `.payload.attempt`. Each attempt records the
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

Polylogue status is **not ingested** for this lane. Polylogue's Datasette
`llm` database source covers calls made and logged by that separate CLI.
