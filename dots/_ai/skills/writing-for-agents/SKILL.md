---
name: writing-for-agents
description: Revise agent instructions, skills, memory and task prose to improve actual decisions and reduce recurring context.
---

# Writing for agents

Global instructions hold durable cross-project rules; repository
`AGENTS.md` holds project-specific decisions and constraints. A Claude
`CLAUDE.md` can import `@AGENTS.md`. Skills hold useful optional procedures.
Code, docs, tools, Beads and Polylogue should retain their own facts rather
than copy them into every prompt. Native memory is for relevant knowledge
not already owned elsewhere.

Resolve installed links and generated files to their declared source before
editing. A running agent retains already loaded text. Keep the automatic
prefix small: descriptions route to the skill; body text answers the
actual task; detailed reference material is read when relevant.
`skill-authoring` owns packaging. No arbitrary length target or required
report for every edit.

Write positive precise constraints. Keep a rule only if it improves a
decision, correctness or a necessary boundary. Remove duplicated guidance,
stale incident workarounds, compulsory skill reads and unnecessary handoff,
claim, review or publication steps. Don't make the instruction file a
project-layout inventory, historical transcript, or task tracker. Prefer
the owning tool's behavior to instructions compensating for a defective tool.
Keep source evidence for real decisions without injecting every historical
quote. Check the changed guidance against the actual workflow and public-data
boundary.

For native memories, inspect actual loaded files and relevant provenance.
Codex consolidates session extracts into `~/.codex/memories/MEMORY.md` and
`memory_summary.md`; an authoritative correction belongs in
`memories/extensions/ad_hoc/notes/` rather than a generated-file edit.
Claude uses scoped project memory and its index. Verify current harness
behavior before changing it. Revise stale facts in place where the native
mechanism permits, retain useful evidence, and remove obsolete active
instructions instead of accumulating tombstones. Do not keep permanent
synchronized copies of multiple memory systems. Polylogue's existing
document, annotation and brief mechanisms are candidates for replacement;
prove usefulness before disabling native memory.

Use observed friction and source ownership to choose a focused review.
When asked to edit, make the actual source change, verify relevant
references and installed behavior, and report the resulting differences.
