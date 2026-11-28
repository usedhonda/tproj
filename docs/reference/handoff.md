# Handoff Note Format

A handoff note lets any agent (Claude Code or Codex, any role) resume work
without the previous agent's conversation history or memory. Notes are
task-scoped and temporary: keep them out of version control (e.g.
`.local/handoff/<task-id>.md`) and retain them after transport or role-change failures. Do not automatically
delete them on task closure; cleanup is a separate explicit action.

## Template

```
# Handoff: <one-line task title>
Task-Id: <tproj-msg task id if any>
From / To: <alias.role> -> <alias.role or "anyone">
Date: <YYYY-MM-DD>

## Goal and scope
<objective, in/out of scope, completion criteria>

## Current state
<done work; changed files; branch/commit ids>

## Verified results
<commands run and their actual results>

## Decisions
<key choices made and rejected alternatives, with reasons>

## Open items and risks
<unresolved questions, known risks>

## Next steps
<ordered, concrete>
```

## Rules

- Record verifiable facts, decisions, and state - never internal reasoning
  or conversation excerpts.
- Reference identifiers (commits, task ids, file paths) rather than pasting
  large content.
- The receiving agent checks current state where needed before building on verified results; do not rerun unchanged successful suites.

## Shared shortcut and recovery

The shared `handoff` skill is installed for both CC and Cdx. A plain `handoff`
request selects the opposite current platform; an explicit target is also
accepted. It saves a timestamped private note first, maintains
`.local/handoff/latest-cc.md` or `latest-cdx.md`, preserves Mode, changes Main
with explicit project selection, and notifies the existing peer through MSG.
This does not create a new agent or expand the authorized task scope.

Note creation, role readback, notification acceptance, and recipient reading
are separate outcomes. Failure of a later step must not delete the note or
trigger an automatic rollback/replay. The receiver can use `handoff read` to
read its fixed latest-note path without changing Role, even without a delivered
notification. Old notes are historical records, not automatic takeover commands.
