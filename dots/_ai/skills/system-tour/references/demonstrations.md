# Demonstrations for a system tour

Choose the demonstration for the question. Begin with the capability the
reader will understand or use afterwards. A CLI command with one output
is usually best in a short code block. For an interactive workflow, show
a meaningful action and observable consequence, not merely launch or
mode switching. Motion earns its place by revealing a transition.
A raw terminal cast is evidence, not a finished teaching artifact.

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

Plan the lesson before recording:

- State the goal, starting conditions and expected end state in ordinary
  words. Make the purpose intelligible without playing the cast.
- Divide the workflow into named chapters. Each shows one action, the
  relevant command or key, the visible change, and why it matters.
- Present focused terminal excerpts or cropped frames at readable size.
  Preserve actual output and label omissions/reflow; do not fake a screen.
  Avoid tiny full-screen shots, fast redraws and long inert waits.
- Give the reader control of pace: manual previous/next, pause and replay
  where useful, with enough dwell time to read commentary. Keep explanatory
  text available independently of playback. For a short cast use timestamped
  captions or marked stills; retain raw cast separately for inspection.
- End with the result, what persisted, and a reproducible first-use recipe.
  Explain how to cancel or undo. For a billing or model choice, leave the
  decision with the operator.

Use synthetic inputs or an explicit fixture driver for safe demonstrations.
A real installed UI driven by a fixture is distinct from a model-generated
interaction. State that distinction, show the actual returned data, and
do not attribute the fixture's choices to the operator.

## Verification

Record the actual commands and exit statuses in the guide's evidence
appendix, with version, source revision, and observation time. Verify the
recording is structurally valid and inspect output. Review the finished
lesson at desktop and narrow widths, verify the actions and consequences
are readable, and check every playback control. Ask whether a still image
would explain the same thing; if so use that instead. A launch succeeded
is not a teaching success. Distinguish fixture inputs and test doubles
from the real interactive program. When the exercise needs an inference request,
use the normal authorized budget and capture mechanism; do not silently
switch provider or billing identity.
