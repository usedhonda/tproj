# tproj Repository Instructions

## Project Overview

tproj is a tmux-based workspace orchestrator for running Claude Code and Codex
side by side. The repository contains a shell CLI, optional extensions, shared
tmux/yazi configuration, and a native macOS SwiftUI application.

Optional features must fail open: a missing GUI, image provider, voice service,
database helper, or bridge must not prevent the core tmux workspace from
starting unless that component is explicitly required by the invoked command.

## Architecture

- `bin/`: core CLI and tmux lifecycle scripts. `bin/tproj` is the main entrypoint.
- `bin/lib/`: shell helpers shared by the core scripts.
- `config/`: public tmux, yazi, and workspace example configuration.
- `extensions/`: optional messaging, hooks, bootstrap, crew, skills, and memory tooling.
- `apps/tproj/`: macOS SwiftUI GUI, split into `TprojApp` and `TprojLogic` targets.
- `tests/`: repository-level smoke coverage for the CLI scripts.
- `docs/`: public project and release documentation.

Keep core behavior independent from optional extensions. Shared shell helpers
belong in `bin/lib/`; GUI-independent Swift logic belongs in `TprojLogic`.

## Build and Test

Run the smallest relevant checks for every change. Common commands from the
repository root are:

```bash
bash tests/smoke-bin.sh
bash tests/test-pane-autozoom.sh
bash extensions/messaging/tests/test-sendability-gate.sh
bash extensions/messaging/tests/test-role-handoff.sh
bash extensions/hooks/tests/test-inbox-check.sh
bash extensions/hooks/tests/test-completion-guard-consult.sh
bash tests/test-install-check-persona.sh
bash tests/test-pane-bg-style-layers.sh
```

For Swift changes:

```bash
cd apps/tproj
swift test
```

For a source build plus GUI restart, use the repository wrapper so stale app
variants are stopped consistently:

```bash
cd apps/tproj
./dev-app.sh
```

Use `./dev-app.sh --release` only when a release build is required. Never
launch the GUI any other way (no direct `.app` open, no manual `.build`
binary): other launch paths run stale variants and invalidate verification.

## Protected Contracts

- `AGENTS.md`, `.gitignore`: tracked contract files. Runtime startup must
  never create or modify them, and must never create a `CLAUDE.md` (enforced
  by `extensions/persona/test-project-bootstrap-contract.sh`).
- `project-bootstrap`, `model-role-router`: tracked symlinks into the sibling
  `general` checkout. Do not materialize or retarget them
  (`install.sh --check` verifies canonical/symlink/installed copies match).
- Generated or ignored runtime artifacts (`.local/`, `apps/tproj/AGENTS.md`,
  `apps/tproj/CLAUDE.md`, `CLAUDE.local.md`): never commit them; their
  generators refresh them.
- Messaging identity and safety gates in `extensions/messaging/` (sender
  verification, relay/fanout/typing/draft guards, role-handoff validation):
  behavior changes require updating the matching contract doc under
  `docs/reference/` and the focused tests in the same commit.

## Runtime Instruction Contract

`AGENTS.md` and `.gitignore` are public, tracked repository files. Claude Code
and Codex both read `AGENTS.md` directly, so there is no tracked `CLAUDE.md`.
Runtime startup must not create or modify them, and must not create a
`CLAUDE.md`.

The ignored local layer is limited to machine- or session-specific artifacts:

- `CLAUDE.local.md` (Claude-only private instructions)
- `.codex/config.toml`
- `.local/`
- `.cc-status-bar.voice.json`

SessionStart and `project-bootstrap --prime` may update only the local layer.
Shared instruction initialization or migration requires an explicit
`project-bootstrap --init-shared` or `project-bootstrap --migrate-shared`
command. Any bootstrap change must preserve the focused contract test's
before/after hash guarantee for the tracked files.

The repository's `project-bootstrap` entrypoint is a tracked symlink to the
canonical implementation in the sibling `general` checkout. Do not materialize
or retarget that symlink in tproj changes. `install.sh --check` verifies the
canonical source, tracked symlink, and installed copy remain byte-identical.

Skills both agents share live in `extensions/skills/<name>/SKILL.md` (plus the msg
skill in `extensions/messaging/skill-msg/`). The messaging runtime installer copies
them into `~/.claude/skills/` and `~/.codex/skills/` and appends the Claude allow
rules sessions need for `tproj-msg` and `tproj-role`; `tproj-remote-setup add HOST`
does the same on another Mac, and `tproj host check HOST` reports drift there.
Keeping the source here means a shared rule is reviewable in a diff rather than
living only in an ignored directory.

Durable project rules belong in this file. Do not introduce important shared
rules only in `CLAUDE.local.md`, `.codex/config.toml`, or agent memory: those
layers are tool- or machine-local and do not reach the other agent.

## Quality Bar and Completion

Behavior and deployment changes follow the
[development change contract](docs/reference/development-change-contract.md),
including its specification template, affected lifecycle acceptance, and
source/installed/loaded/actual-result evidence separation.

A change is complete when all of the following hold:

1. During iteration, run syntax/static checks and the smallest existing
   focused check only when the change could affect it. Do not create a new
   test for every intermediate patch, run heavy/full suites after every
   change, rerun an unchanged green test at the same revision/environment, or
   duplicate worker full-suite evidence in orchestrator verification. Add or
   modify one minimal regression test only after behavior or the contract
   stabilizes, and only for a real bug, externally observable behavior, or an
   uncovered protected contract.
2. Immediately before final output or publish, run the broad suite set defined
   in `.github/workflows/test.yml` once for `extensions/messaging` or
   `extensions/hooks` changes. Rerun it only after a relevant code, test, or
   environment change, or when explicitly required by the user, release, or
   CI. CI may continue to run all suites on push/PR.
3. The installed copy is refreshed for artifacts that `install.sh` distributes
   (verify with `install.sh --check`; avoid running `install.sh` while a tmux
   workspace is live). GUI changes are verified through `dev-app.sh` only.
4. The change is committed with an English conventional commit
   (`feat:`/`fix:`/`docs:`/`test:`/`chore:`), one logical substep per commit.
5. Contract-sensitive changes (startup, installer, messaging, runtime
   contracts) include their focused test updates in the same commit.

## Visual References and Background Artwork

- When a user names existing artwork as a reference, view the actual image and
  read the target project's purpose before generating. Text descriptions alone
  do not establish visual-reference compliance.
- Separate transferable visual principles (style, framing, character scale,
  readability, and scene balance) from domain-specific activity and equipment.
  Derive actions, gestures, and props from the target project, not the reference's
  subject. Preserve established character identity and gender.
- "Background, not portrait" does not imply a distant figure or an empty wide
  room. Match the requested reference's character presence while depicting a
  meaningful project-specific scene.
- Inspect the generated image against both the reference and the target activity
  before applying it. Carry corrections forward cumulatively; remove rejected
  directions from subsequent prompts rather than merely adding contrary words.
- Distinguish generated, applied, visibly verified, and user-adopted results.
  Applying an image does not establish user approval or prove the displayed pixels.

For background-specific guidance, see
[Pane backgrounds](extensions/persona/README.md#pane-backgrounds).

## Handoff

The shared `handoff` skill performs note creation, peer notification, and Main
selection together, preserving Mode. Save the note before external operations.
The receiver's stable recovery entry is `.local/handoff/latest-cc.md` or
`.local/handoff/latest-cdx.md`; `handoff read` reads it without changing Role.
Retain timestamped notes after failures. A note alone never grants new scope or
reopens an obsolete handoff. Report saved, role-changed, notified, and read as
separate outcomes.

Work must be resumable from the local worktree state plus the handoff note,
without conversation history or agent memory. When handing off between agents
(either direction), record scope, current state, verified results, open risks,
and next steps in a handoff note (template:
`docs/reference/handoff.md`; instances live outside version control, e.g.
`.local/handoff/`). Do not rely on conversation history or agent-local memory
for anything the next agent needs.

## Contribution Rules

- Keep changes scoped to the requested behavior; avoid unrelated formatting or refactors.
- Preserve existing CLI and GUI behavior unless the task explicitly changes it.
- Add or update focused tests when changing startup, installer, messaging, or runtime contracts.
- Keep tracked documentation and examples free of credentials, user-specific paths, and machine-specific instructions.
- Use ASCII shell operators and arrows in shell scripts (`!=`, `<=`, `>=`, `->`).
- Use English conventional commit messages such as `feat:`, `fix:`, `docs:`, `test:`, and `chore:`.
- Do not add generated build output, local logs, or ignored runtime artifacts to commits.

Before committing, inspect `git diff --check`, run the relevant tests, and confirm
that only task-related files are staged.
