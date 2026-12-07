---
name: system-tour
description: "Prepare a top-down overview, orientation, tutorial, manual, reference or cheatsheet for a system, project or installed tool; teach the operator how to understand and use it."
---

# System tours

Help the operator acquire a mental model of a system they already own or
are learning. They may know the underlying technical concepts while never
having used the implementation that agents built. A changelog, code census
or inventory of commands is not that mental model.

Start with a short, complete overview. Then make deeper understanding and
hands-on use easy without requiring the reader to consume every detail.

## 1. Establish the subject

- Resolve the actual system, installed tools, source checkout, revision and
  relevant design documents. Prefer the current owner to archived summaries.
- Determine the intended use from the request and known operator intent.
  Separate what exists in source, what is installed, what is running, and
  what is merely designed. State any important discrepancy.
- Select the smallest evidence sufficient to explain the system. Read its
  public command surfaces and a few representative end-to-end paths before
  reading implementation details. For a large system, use a small number
  of coherent subsystem inquiries and integrate their findings yourself.
- Keep credentials, private records and irrelevant host detail out of the
  guide. Read command help and safe metadata rather than dumping settings,
  environment variables or captured conversations.

## 2. Construct the mental model

The first screen or page should answer:

- What problem is this system for, and when would I reach for it?
- What are its few essential concepts and how do they relate?
- What goes in, what comes out, and where does it live?
- Which responsibilities belong to it and which belong elsewhere?
- How do I enter it, inspect its state, and get out?

Choose a small number of meaningful axes rather than reproducing the source
directory tree. Draw an ownership, data-flow or interaction diagram when
relationships are the hard part. Label edges with what actually crosses a
boundary. Distinguish actual architecture from intended future architecture.

For multiple projects, begin with the portfolio: purpose and authority of
each project, shared infrastructure, data/control flows and common operator
entry points. Then zoom into one project or workflow. Do not force a
hierarchical tree onto relationships that are genuinely graph-shaped.

For a feature, explain the affordance and experience from the user's point
of view before its API or implementation. For a conceptual subject, start
with an intuitive model, then the precise definition, examples, and limits.

## 3. Teach by progressively revealing detail

Produce one guide with coherent reading depths, not four disconnected reports:

- **Overview:** the mental model and a few choices that matter.
- **First useful experience:** one to three short, complete tasks. Include
  prerequisites, exact steps, expected visible result, and how to stop or
  undo. Explain why each step matters.
- **Reference:** group commands, controls and settings by intent. Provide
  syntax and compact examples verified against current help or source. Link
  to authoritative documentation for rarely used options.
- **Architecture:** only the depth that helps explain surprising behavior,
  tradeoffs or future extension. Give a map of important files and owners.
- **What remains uncertain:** present missing or untested capabilities where
  they affect use; do not turn gaps into a compulsory lesson plan.

The operator need not be a novice. Omit basic programming explanations
unless they are prerequisites. A guide is successful if its overview stands
alone and a reader can do something useful immediately after reading it.
Offer optional exercises or questions only when they serve learning.

## 4. Demonstrate the real experience

Use safe representative workflows in a disposable directory or fixture.
Never mutate live stores or spend unapproved money just to produce a demo.
Check installed command syntax, actual output and important exit conditions.
A source-only example is still useful if explicitly identified as such.

When interaction or motion explains more than text, consult
[references/demonstrations.md](references/demonstrations.md). Demonstrate a
meaningful task, not merely launch or navigation. Turn the recording into
a readable lesson: orient the reader, label actions, explain consequences,
and pause at important states. A raw cast is supporting evidence, not the
lesson. Prefer annotated, paced chapters or focused frames; use static text
when motion adds nothing. Label synthetic drivers and simulated output.

## 5. Deliver and retain

Choose the output that matches the task. Use an inline compact overview for
quick orientation, Markdown for editable or canonical reference, and
`html-report` for a navigable, progressive-depth human-facing guide. A
single self-contained HTML page often makes sense for top-down tours; keep
its core readable offline without JavaScript. Reuse the current report
template and existing publication mechanism rather than building a wiki
or documentation service just for the tour.

Retain the guide with the subject's private analysis or documentation
material. Keep tracked documentation neutral and free of private captures.
Record source revisions, observed version, data-as-of time, commands checked
and limitations. Embed short safe excerpts so the guide is usable away from
the machine. Link only the intended output and assets; never publish a whole
analysis directory. If asked to update, inspect the changed owner surfaces
instead of regenerating stale prose from memory.

Before delivery, check that a reader can identify the purpose, key concepts,
normal entry point, at least one complete workflow, ownership boundaries,
and what was not verified. Test command examples where safe. Verify the
artifact's links, rendering and any interactive controls; report actual
verification, not intended behavior.

Use this skill for "show me the big picture of this project", "I haven't
used the custom tool you made", "make a manual/cheatsheet", or "teach me
how these pieces fit". Use the owning investigation, operation or reporting
skill for status checks, implementation tasks, incident diagnosis or reports
that do not require teaching. Do not impose a guide on every small answer.
