# tproj (SwiftUI)

Native macOS app for controlling and monitoring `tproj` workspaces.

## Development Run

## Runtime Rule: Current SwiftPM GUI

The development launcher uses SwiftPM's current `.build/debug/tproj` artifact.
Only the current SwiftPM debug artifact is selected for development. Use the
wrapper for development launches:

```bash
cd apps/tproj
./dev-app.sh
```

To make `tproj` always launch this development app from any project:

```bash
cd apps/tproj
./dev-setup.sh
```

`dev-setup.sh` does two things:

1. build + launch the current SwiftPM debug GUI
2. sync latest `bin/tproj` into `~/bin/tproj`

Verification rule:

- Only one `tproj` GUI process should be running.
- The running process must be `apps/tproj/.build/debug/tproj` (or its SwiftPM-resolved target).

## Recommended Development Command

Use this as the normal development flow:

```bash
cd apps/tproj
./dev-app.sh
```

This command runs:

1. `swift build`
2. launch the new GUI and confirm its process is alive
3. retire only the previous GUI PID, leaving tmux and agent panes untouched

## Build `.app`

```bash
cd apps/tproj
./build-app.sh
open dist/release-app/tproj.app
```

Output:

- `apps/tproj/dist/release-app/tproj.app`

## Build Distribution DMG

> **Maintainer-only.** Signing, notarization, and Homebrew tap publishing are part of the maintainer release pipeline. Regular users and contributors only need `./dev-app.sh` or `./build-app.sh` above.

```bash
cd apps/tproj
./scripts/release.sh
```

Output:

- `apps/tproj/dist/release/tproj.dmg`

DMG contents:

- `tproj.app`
- `Install tproj.command`
- `README-QuickStart.txt`
- `tproj-cli-payload.tar.gz`

Before running release, create `apps/tproj/.local/release.md` with signing and notarization values.

## Runtime Dependencies

- `tmux`
- `tproj` CLI
- `yq` (workspace config parsing)
- `tproj-mem-json` (optional; Memory section only — installed via the memory extension with `./install.sh --with-memory` or `--all`)

## Shared Monitor Output

The app periodically writes monitor status to:

- `/tmp/tproj-monitor-status.json`

Other CC/Codex panes can read this JSON to observe the same live monitor state.

## Layout Action Log

Topology mutations (`Add` / `Drop` / reorder) append action logs to:

- `/tmp/tproj-layout-actions.log`

Quick check:

```bash
tail -f /tmp/tproj-layout-actions.log
```


## Project terminal dock

The terminal button opens the same enlarged app terminal dock for local and
remote projects. Remote tabs use the existing `tproj-remote-client shell`
transport and display the host in the tab title. Tabs are identified by host
and project path, so identical paths on different hosts remain separate.
Terminal buttons do not add or remove tmux workspace panes.

Select terminal text and press Command-C to copy; Command-V pastes and
Command-A selects all. Right-click provides the same clipboard actions.
Clipboard shortcuts apply only to the focused embedded terminal.

Hide keeps terminal tabs alive. Closing a tab ends that shell only, not the
project AI sessions. A remote shell exit closes its tab instead of exposing a
local prompt under a remote title. Finder is available only for local tabs.

## Workspace Stop ownership

The toolbar **Stop** action and `tproj stop` stop locally owned agents and
close local workspace panes. Panes tagged with `@remote_host` are attachments:
neither interrupt keys nor exit commands are sent through them. Closing these
attachments leaves the remote tmux sessions and agents running, so another
client can reconnect. Stop remote sessions explicitly from tproj on their own
host (the existing explicit remote-agent stop control remains available).

Remote agent launch commands explicitly preserve the host helper's resolved
`PATH` inside the tmux pane shell. Resolving the CLI executable alone does not
ensure that its `env node` shebang or child tools can be found after shell startup.

Remote workspace badges distinguish a stopped agent (**Resume**) from a closed
local view (**Reconnect**); neither removes the project row. Explicit resume
retains the stored launch, while automatic network recovery never starts an agent.
Remote controls and the terminal dock use the current bundled client. Build and
launch validate source/bundle/staged critical scripts; stale staged scripts are
re-extracted even if a saved seed marker incorrectly claims they are current.

## Workspace list recency

Active columns retain their tmux order. With `Order: Recent`, inactive projects
appear below them in descending recent-use order. Successful GUI launches and
column-close actions update the saved recency timestamp, including remote
worktree paths; these updates preserve the automatic-start selection. The
remote host label uses a brighter bold style without taking a separate row.

A focused regression check for this behavior is `python3 tests/test-workspace-recency.py`
from the repository root. It exercises the GUI methods without opening or closing
real agent sessions.

The pinned SwiftTerm forkpty release has an upstream selection-extraction
regression: every selected range collapses to an empty range. `build-app.sh`
applies the narrow [upstream fix](https://github.com/migueldeicaza/SwiftTerm/commit/87b8f6d4df2d0f3bd5ea1c825ed44b1759a44f57)
with `patch-swiftterm-selection.py` before compiling, without adopting the later
process-launch backend. The patch is idempotent and refuses an unknown source
shape. Run `python3 tests/test-terminal-clipboard.py` from the repository root to
check forward/backward copying and safe patch application.
