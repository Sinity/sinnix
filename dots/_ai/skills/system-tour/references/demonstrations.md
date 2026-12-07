# Demonstrations for a system tour

Choose the demonstration for the question. A CLI command with one output
is usually best in a short code block. A TUI navigation workflow benefits
from a real terminal cast, and a changing state or visual relationship
may benefit from an offline interactive example. Do not make a long
recording merely to prove the tool launches.

## Safe recording

1. Check the installed executable and help. Choose a harmless workflow
   that requires no private material, live-data edits or unexpected inference.
   Use an isolated directory and synthetic inputs. Record only the intended
   process, not the user's whole desktop or terminal history. Avoid recording
   authentication, environment dumps, shell history or secret prompts.
2. If asciinema is available, inspect `asciinema rec --help` and record a
   short actual terminal run; prefer output-only capture. Set a useful
   terminal width. For an automated TUI tour use a PTY, recorded input
   actions and a bounded timeout. Do not send a natural-language prompt
   to a paid agent without the operator's authorization. Stop at a known
   safe exit state; never leave an accidental process running.
3. Inspect the resulting cast or screen. Check nonempty output, correct
   command, expected visible state and clean exit. Scan for private content.
   Retain the original safe recording and a short companion explanation.
   If recording fails, say so and fall back to tested text or screenshots.
4. Use the existing report/attachment mechanism for delivery. A cast file
   is playable with the installed asciinema player; include the verified
   command and a fallback excerpt. A browser illustration of interaction
   is not a real terminal recording; label it accordingly.

## Teaching sequence

Explain where the reader is before pressing keys. Use one purposeful
action at a time, show what changes and mention the way back. Keep the
ordinary path short and move less common variants to the reference.
For choices such as model selection or a billing mode, explain the
consequence and leave the actual decision with the operator. Show what
remains possible even if an optional dependency or provider is unavailable.

## Verification

Record the actual commands and exit statuses in the guide's evidence
appendix, with version, source revision, and observation time. Verify the
recording is playable or at least structurally valid and inspect output.
If a demonstration used a synthetic test double, distinguish it from the
real interactive program. When the exercise needs an inference request,
use the normal authorized budget and capture mechanism; do not silently
switch provider or billing identity.
