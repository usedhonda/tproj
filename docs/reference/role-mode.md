# Role mode contract

Roles between the Claude and Codex panes of a column are normally decided by model
tier. A **role mode** lets the user override that per project: under a declared mode
the side that receives the user's direct prompt does the work, and the other side
only advises. This document is the contract for how that mode is stored, read, and
enforced.

## Modes

| Mode | Who leads | The other side |
|---|---|---|
| `collab` (default) | tier decides, as before | tier decides, as before |
| `assist` | whichever side the user prompted directly | advises: read, search, review, answer when asked |
| `solo` | whichever side the user prompted directly | stays out unless asked something directly |

The GUI may also store `main: "cc" | "cdx"`: the pane the user intends to talk to.
This is deliberately separate from role `lead`. It controls display/navigation only;
moving the actual conversation still determines the working side under a declared
mode, and tier still decides role authority under `collab`.

## State

- **One file per project**: `<project>/.local/role-mode.json`
  (the relative location can be overridden with `MODEL_ROLE_MODE_FILE_NAME`).
- The file's location is its scope. Declaring a mode in one project never affects a
  neighbouring column, and two projects hold different modes at the same time.
- **Absent means `collab` with no main preference.** So does an unreadable file, an unrecognized mode value,
  and a project that cannot be resolved to a local absolute root. A local router
  cannot read an `ssh://` tag as a project root; remote projects are queried on
  their host using their absolute remote path instead.
- Declaring plain `collab` deletes the file. `collab --main cc|cdx` keeps a file only to
  retain the conversation preference; role resolution remains ordinary `collab`.
- The file is **not** cached into pane options. Every hook reads it on every turn,
  which is what makes a mode apply to panes created after it was declared, with no
  registration step, and what makes a change reach a pane that started before it.
- Remote-host startup fills missing pane role metadata with the same safe
  defaults as local startup, without replacing an existing resolved epoch or
  role. The first agent prompt still performs authoritative router resolution.
- The retired workspace-wide file (`~/.config/tproj/role-mode.json`) is **never read**.
  A leftover copy cannot re-impose a mode on anything.
- Living under `.local/` keeps the file out of version control and inside the Codex
  work root, so either agent can act on "switch to solo" said in conversation.

Shape:

```json
{"mode": "assist", "main": "cdx", "set_at": 1786400000, "set_by": "gui", "source": "tproj-gui"}
```

`set_by` records the **actual declarer**: an agent pane records its own alias
(`tproj.cc`), a plain terminal records `user`. It is echoed in every injected
`[Model Role Runtime]` block as `mode=assist (set 2026-08-16 12:34 by tproj.cc)`.
An agent runs the user's shell and can always clear its own gate, so this provenance
line is the mitigation: widening its own permissions leaves a trace the user sees on
every turn.

## Reading and declaring

`model-role-router mode [--project DIR] [--json]` is the **only** supported reader.
Nothing else parses the file. The project defaults to `TPROJ_PROJECT`, then the
pane's `@project` tag, then the caller's cwd.

`tproj-role` is the front end:

```sh
tproj-role                # this project's mode
tproj-role assist        # declare for this project
tproj-role solo --project /path/to/other
tproj-role collab --all     # every local project in workspace.yaml
model-role-router mode assist --main cdx --project /path/to/project
```

Callers must treat a missing router, a non-zero exit, or unparseable output as
`collab` and keep their existing behaviour, never as "no mode, so no enforcement".

## Enforcement

| Surface | `collab` | `assist` / `solo` |
|---|---|---|
| Injected context | unchanged, no `mode=` line | `mode=` line plus a mode-specific directive |
| Role resolution | tier and message markers | the mode alone, resolved **before** any marker |
| PreToolUse deny | orchestrator may not edit or run mutating git | the advising side may not; the leading side may |
| Automatic role handoff | as before | suppressed |
| `tproj-msg --new-task` to the opposite same-column peer | allowed | rejected before task creation or delivery; ordinary consultation remains allowed |
| Delegated-task lifecycle (`tproj-completion-guard`) | as before | suspended, **scoped to the guard's own project** |

Role resolution happens before `[Role-Handoff:]`, `[Task:]`, and an `Orchestrator:`
line in a message body are considered. Resolving it afterwards would let one stale
handoff sitting in a queue pull a pane back under the arrangement the user had just
replaced. A mode change also advances the role epoch, so handoffs already in flight
are dropped as stale by the existing epoch check.

The advising side's edit deny is a hard deny, which is safe because a pane only holds
that role while handling a message from the other side. A direct prompt from the user
makes it the leading side on that turn, so the gate never blocks the user's own
request.

The messaging gate is deliberately narrower than a general communication ban. Under
`assist`, an ordinary message to the opposite peer is still a consultation. A
`--new-task` (including `--role-handoff --new-task`) to that same-column peer is
rejected with `assist_peer_is_advice_only` before liveness checks, task-id creation,
database writes, or `send-keys`. `--user-authorized` does not bypass the mode: the user
can instead prompt the other pane directly or change the mode. Tasks to a distinct
subagent are unaffected.

## Who leads (`lead`)

`mode --json` also reports `"lead": "cc" | "cdx" | ""` — which side is main for the
project right now. It is derived, not stored: the registry records that the last
directly prompted side resolved to `solo-fallback` (declared modes) or that a side
is `orchestrator` (collab), and the newest such entry wins. The router is the only
interpreter of registry entries; the GUI and CLI ask it rather than parsing the
cache themselves. An empty lead means no pane of the project has resolved a role
yet.

## Who the user talks to (`main`)

`mode --json` reports an optional `"main": "cc" | "cdx" | ""`. Unlike `lead`, this
is stored user preference and is never consulted by role resolution. The GUI uses it
to mark the intended conversation pane; when empty it falls back to displaying the
derived lead. `--main derived` clears the preference.

## Visibility

- tmux status line: `tproj-role --status-segment` shows ` role:<mode>·<lead>` for
  the **focused pane's project**, and nothing under `collab`, so an undeclared
  workspace keeps its old status line.
- The tproj GUI shows a first-row menu per project. Its `Mode` section selects
  Collab/Assist/Solo and its `Main conversation` section always selects CC or Cdx.
  The GUI, the CLI, and the stored file all use the same three words. They did not:
  the GUI used to show `Team` for the stored `auto`, which is how one mode ended up
  with two names and why an agent asked to change it could not tell what it had done.
  An unset stored preference displays the derived lead, or Cdx when no lead exists.
  The compact badge shows only the mode (`Collab`, `Assist`, or `Solo`); clicking
  it exposes the detailed checked choices. The chosen conversation side's button
  is the sole always-visible main indicator and is tinted with the mode colour.
  The GUI reads and writes through `model-role-router mode` on the machine
  running the project. For remote projects, `tproj-remote-client mode-status` /
  `mode-set` calls that router over SSH. Pane backgrounds use the same remote
  status for the conversation-main marker, including when no same-path local
  checkout exists.
- In every mode, the GUI reads CodexBar's selected-account history snapshots
  from Application Support every five minutes: CC's `session` window must be
  300 minutes, and CC/Cdx weekly windows retain the existing weekly validation.
  It also reads the exact
  `claude-weekly-scoped-fable` window from CodexBar's local structured CLI output
  when available; it never reads provider credentials or stores the CLI's identity
  fields. The last valid aggregate Fable snapshot is cached in app preferences until
  its reset, so a relaunch or a transient missing/malformed CLI response does not
  remove the row. No account identifier or raw CLI object is cached.
  For each weekly window, it derives the window start from that provider's own
  next reset minus seven days, calculates the average burn since that start,
  and projects usage at that provider's next reset. The CC 5-hour session
  displays only current percentage left and time until reset; it has no
  projection, pace marker, or weekly notice role.
  User-facing GUI and conversation notices follow CodexBar's remaining-capacity
  vocabulary: current weekly percentage remaining, time until reset, and projected
  percentage remaining at reset. The projected-used percentage remains internal to
  alert evaluation and is not shown as an unexplained standalone number.
  This account-global display appears once in a collapsible `Capacity`
  section directly below `Current Workspace`, not in every project's role-mode
  menu. CC has `5h`, `Weekly`, and optional `Fable` rows; Cdx has a `Weekly` row.
  Headroom compares Cdx with CC Weekly because Fable is a model-scoped constraint.
  Missing session, weekly, or Fable data affects only its own row; the other
  rows remain visible with independent unavailable placeholders. Each weekly
  row gets one thin centered pace bar: the fixed middle line is the
  burn rate that would use exactly 100% at that provider's own reset, while the
  coloured marker shows the current linear burn rate. The shared English axis is
  `Over / Target / Spare`; fixed-width `Left`, signed `Margin`, and compact `Reset`
  columns avoid overlap in the narrow sidebar. Row labels retain provider identity
  colours, while the pace number, segment, and marker use the alert thresholds:
  green below 90% projected use, yellow from 90% through 99%, and red at 100%
  or above. Margin is `100 - projected use`: negative values appear left in red,
  zero is the center target, and positive spare capacity appears right in green.
  The panel never switches `main`.
  The panel retains each last valid snapshot until that provider's reset so an
  irregular CodexBar refresh cannot make the display disappear. A valid current
  snapshot always keeps its `Left` and `Reset` values visible; until a window has
  one hour and 10% actual use, only its `Margin` and pace marker stay neutral.
  Alert assessment starts only after one hour and 10% actual use, and requires both provider
  snapshots to be no more than 30 minutes old. Red means the main projects
  100% usage; yellow means either 90% projected usage or a meaningful allocation gap
  (main at least 75%, other at most 60%, and at least 20 points apart). Recovery uses
  a lower band (main below 80% and the relative condition substantially cleared) to
  avoid flapping.
- The GUI writes only fixed enums, timestamps, and aggregate percentages to
  `~/.local/state/tproj/weekly-pace.json`; no account key, email, or raw CodexBar
  object is copied. `tproj-inbox-check` may inject a completed Japanese notice into
  the next normal response. One machine-global ledger at
  `~/.local/state/tproj/usage-notice.json` deduplicates across projects and CC/Cdx:
  critical escalation is immediate, critical reminders are at most every four
  hours, advisory reminders every twelve hours, and recovery is emitted once.
  Missing, stale, malformed, or unwritable optional state is silent and fail-open.
- The chosen conversation-main pane receives one shared warm-violet additive wash
  and a three-pixel edge in the existing background underlay; CC and Cdx do not use
  different pane hues. The other pane keeps its image but receives a slight dark
  scrim. The wash compensates for Ghostty transparency, while the edge remains the
  primary cue. A mode/main
  change runs only the fast manifest sync and never regenerates persona images.
  Warning yellow/red and conversation-main violet/cyan come from separate palette
  entries. The GUI never fetches provider usage directly or switches main automatically.

## Escape hatch

```sh
rm <project>/.local/role-mode.json
```

The state is one file per project, so this returns that project to `collab` even if
the router itself is broken. `tproj-role collab` does the same thing.

## Consulting the peer in `assist`

`assist` makes one pane the working side and the other an advisor. The working side
consults early when a second opinion can still change a plan, architecture choice,
or risky implementation boundary, then continues safe in-scope work without waiting.
Consultation is advice, not permission: it never changes role authority or goal
status and never blocks mutation, commit, Stop, or completion.

`intent-guard start --assist-consult adaptive|wait|send|none` remains accepted for
backward compatibility and audit history, but its values are non-blocking hints.
New task runs default to `send`. A peer that is offline, busy, quota-limited, or slow
does not freeze the working side. A later reply is considered when it arrives; an
`intent-guard advice` record may preserve the decision, but it is not required to
continue or finish.

A consultation is a send made with `tproj-msg --consult`, recorded as
`messages.msg_kind = 'consult'`. Ordinary traffic does not count: a status report, or
the router's own pairing ping, would otherwise satisfy an obligation that is supposed
to mean "you asked someone". Rows whose delivery was rejected or errored, and the
empty-bodied caller-audit rows, are excluded too.

`--consult` is a plain send to the peer and nothing else. It is rejected together with
`--new-task`, `--role-handoff`, `--user-authorized`, `--force`, `--fire`,
`--allow-relay`, and `--allow-fanout`: each of those either hands the work off instead
of asking about it, or overrides a delivery policy. Accepting the combination would
mislabel delegation or guard bypass as advice.

The audit boundary is the task run itself. `intent-guard start` stamps a fresh
`task_run_id`, `check` leaves it, and `tproj-msg --consult` copies it onto the message
row as `messages.task_run_id`; audit attribution requires an exact match. Time cannot
carry that boundary: `created_at` has one-second resolution, so a consultation sent for the
previous task would satisfy the next one whenever the two share a second. Sender and
the audit lookup both find the run by owner (tmux session plus pane alias) rather than by project
path, so neither has to agree with the other about a working directory.

That lookup needs the owner to have exactly one run, which entries keyed by cwd do
not give for free: starting a task from a second directory left the first one active
under its own key, and a lookup by owner then had two candidates. `intent-guard
start` therefore supersedes the other active entries that name the same owner, so one
pane owner has one active run. Entries that name no owner are legacy and are left
alone. Sender and the audit lookup both refuse to choose: zero or more than one match
yields no run, and no run means no task-run attribution. The older
`started_at` field is sticky across starts and cannot serve as a boundary at all.

Peer replies remain ordinary `[from:...]` messages and therefore retain the shared
reply duty in the operating contract. Hazard-level advice should also be surfaced in
the completion report as adopted, partially adopted, or rejected with a reason. These
are communication and audit duties, not execution gates.

### Mid-task course checks

After a shell tool reports an explicit non-zero exit, the runtime may record a
semantic course check with `intent-guard reflect --assessment
expected-progress|course-correct|stuck --evidence "<what changed>" --next "<one
discriminating action>"`. Payloads without a proven exit field fail open; simple
predicate commands such as `grep`, `rg`, `cmp`, `diff`, and `test` do not become
failures merely because their predicate is false.

- `expected-progress` and `course-correct` may clear a reflection only with concrete
  one-line evidence and a next discriminating action.
- `stuck` and a repeated machine-computed command signature are strong signals for a
  fresh consultation, regardless of self-classification.
- A recorded follow-up consultation carries a monotonic `messages.id` newer than the
  failure anchor. Timestamps and raw failure output are not persisted.
- `assist` applies this to the working `solo-fallback` side; `collab` applies it only
  to the worker, without changing ACK/DONE/BLOCK lifecycle state. `solo` never runs it.

Safety containment stops the unsafe action, not the whole goal: when a safe
alternative remains, the working side consults and continues. Consultation never
authorizes Intent Drift; changed scope still requires the user's approval.

`intent-guard` remains the only writer of the task-run reflection state and keeps a
bounded audit of continue/consult outcomes. Reflection and consultation never gate
mutation or completion and never authorize scope drift: an Intent Drift failure still
requires user approval before out-of-scope work resumes.

## Tests

- `general/system/model-role-router/test-model-role-router.sh` — state file defaults
  and fallbacks, per-project isolation, the legacy-file ban, remote-project refusal,
  role resolution per mode, marker precedence, non-blocking assist advice, and the
  return to `collab`.
- `extensions/hooks/tests/test-task-lifecycle.sh` — lifecycle enforcement suspended
  under a declared mode, preserved under `collab`, the router-unreadable fallback, and
  the project scoping of the guard's mode query.
- `tests/smoke-bin.sh` — `tproj-role` read paths survive a checkout with no
  installed router.
- `extensions/hooks/tests/test-completion-guard-consult.sh` — consultation audit
  behavior and the invariant that no consultation or reflection state blocks work.
- `general/system/intent-guard/test-intent-guard.sh` — the task run identity is
  stamped by `start`, left alone by `check`, and refreshed by the next `start`.


## Bounded display queries

Automatic GUI, pane-background, inbox-usage and tmux-status JSON queries use
`tproj-role-query`, on the machine that runs the project. It invokes only the
canonical router and validates its mode/main/lead values; it does not derive
role, identity or permissions itself.
One nonblocking lock per host-local router/project spelling prevents overlapping
execution across callers. Paths are normalized lexically without accessing the
project volume; different symlink spellings have distinct keys, not guessed
filesystem equivalence. Successful JSON is cached for three seconds; failures
return nonzero and suppress further execution for thirty seconds. Last successful
display data is retained separately, never promoted to fresh success on failure.
The tmux segment additionally reuses its last successfully rendered label for up
to fifteen seconds per project spelling, because tmux reruns it on every status
redraw (agents animating a pane title trigger about one a second) and starting
the helper each time is the cost. That reuse starts no interpreter and takes no
lock. A failed query still renders nothing and is never stored; a mode written
directly through the router can therefore take up to eighteen seconds to appear
there, while a `tproj-role` declaration drops stored labels and appears as soon
as the helper's own three-second answer expires.
GUI failure keeps its prior display and marks it stale. Unstarted disabled
projects are not polled; live columns remain eligible. GUI polling reserves each
key before awaiting and uses normal three-second local/fifteen-second remote
intervals only after success.

The helper starts a dedicated process group for its read-only query, bounds it to
four seconds (outside the router's own three-second deadline), kills remaining
owned group members and allows at most another half second to reap its child
before closing pipes and releasing the lock. Group signals are sent only while
the helper still owns an unreaped leader; a normally completed and reaped PID
is never used as a later signal target. The canonical read-only router is not
a launcher for detached background jobs. A timeout or incomplete cleanup
always returns failure, even if the leader had exited zero. SIGTERM,
SIGINT and SIGHUP use the same cleanup. Remote mode-status execs this helper;
SSH disconnect does not remove the remote deadline. SIGKILL of the supervisor or
an OS syscall that cannot complete signal handling cannot be guaranteed cleaned
up; the canonical router's independent deadline remains the backstop. No global
process-name kill, agent-session termination or role mutation is involved.
Normal mode writes and their immediate readback remain unchanged.
