# Remote attachment terminal lifecycle

Local workspace Stop/kill, column removal, and individual pane closure own only
the local remote attachments. They must not send interrupt or exit keystrokes
into those attachments. The remote agents and their tmux sessions remain under
the owning host's tproj controls and can be attached from another client.
Remote-host-created sessions carry `@tproj=true` on their own tmux server so
that the owning host's normal Stop/kill can discover and terminate them.
The pane-close and column-close helpers are included in runtime hash validation,
so a bundled stale helper cannot silently restore remote exit forwarding.

`tproj-remote-client attach HOST ABS_PATH cc|cdx` attaches SSH to an existing
persistent remote agent pane. The local client supervises SSH until it exits;
it reconnects after transport loss, but never restarts the remote agent or
replaces its session.
`reattach` starts the same supervisor using only an already-existing role
session. Other client actions retain their noninteractive SSH behavior.

When an operator has already verified an agent on a named tmux server,
`tproj-remote-client reattach HOST ABS_PATH cc|cdx --socket NAME` uses that
server for the initial view, every reconnect, and the final status check.
The socket name is explicit and local to this invocation. It affects neither
workspace discovery nor startup. If the named session is missing, the view
exits without searching other servers or starting an agent.

Before attachment, the supervisor snapshots the controlling terminal settings
through `/dev/tty`. After SSH exits, including disconnect and forwarded
`SIGHUP`, `SIGINT`, or `SIGTERM`, it disables mouse tracking and encodings,
focus reporting, bracketed paste, kitty keyboard reporting, xterm modified
keys, and application cursor/keypad modes. It then restores the saved terminal
settings and flushes queued input before returning to the local shell. Mouse
reports queued during a disconnect must not become shell commands.

SSH inherits the terminal input/output unchanged while attached. Its normal
exit status is preserved; signal termination is represented as `128 + signal`.
The supervisor forwards termination signals and waits for SSH before cleanup.
When there is no controlling terminal, attachment still works and produces no
terminal reset sequences on redirected output. Terminal cleanup is best-effort
if the terminal disappears; uncatchable `SIGKILL` cannot run cleanup.

Python 3 is already required by the preceding peer-ledger refresh. The cleanup
uses only its standard library. Verify locally without network changes using
`bash tests/test-remote-client-tty.sh`, which exercises a fake SSH process on a
PTY, typed input, queued mouse reports, exit status, and signal forwarding.

## Shared recovery policy

CC and Codex use the same transport policy. Interactive attachments request SSH
server-alive probes every 15 seconds with 3 missed replies, a 10-second connect
timeout, and retry after approximately 1 second (no long backoff). An available
macOS network signature is sampled about once per second with a bounded query;
a changed signature refreshes only the locally owned SSH process. A wall-clock
loop gap over 4 seconds likewise refreshes a potentially stale transport after
wake. These are polling-based detection, not a guarantee of instantaneous OS
notification or reachability. Once the server is reachable, recovery should take
seconds; DNS, authentication and remote availability can still delay or prevent it.

Only transport failure (SSH status 255) or detected transport refresh retries.
A normal detach, explicit HUP/INT/TERM, or remote non-transport failure stops.
Noninteractive attachment remains one-shot. Retry uses batch authentication;
it must not wait on repeated password prompts. Offline typing is discarded,
never queued for later execution. Terminal input modes are reset between attempts.

Recovery calls the host helper `reattach`, never `ensure` or `attach`. It checks
the existing role session, project/role pane tags and live pane before attachment.
A missing session returns an error without catalog registration, CLI update,
agent launch or session creation. Legacy shared-pair sessions are not silently
migrated. Explicit startup remains separate from recovery.

Focused proof: `bash tests/test-remote-client-tty.sh` and
`bash tests/test-remote-reattach.sh`. No real network outage is needed.

## Optional mosh transport

A line `HOST mosh` in `~/.config/tproj/remote-transport` on the attaching Mac
selects mosh for that host when `mosh` is on the local PATH. Without the line,
or without local mosh, attachment uses the SSH supervisor above unchanged.
mosh echoes typing locally and keeps the session across latency spikes, address
changes and sleep, so the supervisor neither reaps nor retries it. The remote
command runs as `/bin/sh -c` with `mosh-server` resolved from the Homebrew
paths and a UTF-8 locale. A nonzero mosh exit within 30 seconds (for example a
missing `mosh-server` or blocked UDP) falls back once to the SSH supervisor
with the same command. A later nonzero exit of an agent attachment falls back
once to SSH using `reattach` only; it cannot create a session or restart an agent.
A successful exit (including explicit mosh detach) and a forwarded signal remain
final. A later project-shell exit remains final rather than opening another shell.
Interactive SSH and mosh SSH bootstrap disable control connection multiplexing
(`ControlMaster=no`, `ControlPath=none`), leaving management/tunnel SSH config
unchanged. Existing connected clients are not forcibly replaced. Terminal
mode reset and termios restore on exit are the same as for SSH.

Focused proof: `bash tests/test-remote-client-mosh.sh`.

## Explicit startup of an ended pane

A new role pane is tagged and configured to retain failures before launching
the agent. The launch shell enters the project before updates or agent startup,
so a project path inaccessible from the tmux server produces a visible error.
An unsuccessful exit keeps its output on the owner host and appears as stopped
in both list and status. The bounded exit status check reports the retained exit
code, including after mosh closes. Explicit Stop can remove the retained pane.

A retained tmux pane with `pane_dead=1` is stopped, regardless of its saved PID.
Explicit `ensure`/`attach` restarts that dead pane without `-k`, preserving its
stored launch argv (including an exact native resume ID). Explicit fresh or
no-update startup uses the corresponding newly generated launch command instead.
A live occupied pane is never replaced. Recovery-only `reattach` still rejects
an ended pane: losing a network connection cannot start an agent.

## Normal exit, reconnect and explicit resume

The workspace observes server CC/Cdx state separately from the local attachment
pane. A retained local pane is not proof the remote agent is running. A stopped
agent exposes **Resume**; a closed local view exposes **Reconnect**. The row is
retained rather than removed. Unavailable/unknown state exposes **Check**, not a
false running indicator. The action reads server status immediately: stopped
permits explicit `ensure` followed by `reattach`, while a running agent uses only
`reattach`. Failed status reads do not authorize startup. Automatic network
recovery never launches an agent. Goal pause/resume remains the agent's own UI.

After an interactive transport ends, the client makes one bounded read-only
status request (no terminal input) and reports ended / still running / unavailable.
Normal exit is not silently presented as a network crash or successful execution.
The GUI refreshes state through its existing periodic remote observation.

All GUI remote controls and remote dock sessions resolve the bundled runtime
client, not a stale independent home-bin copy. The build verifies four critical
scripts (`tproj`, `tproj-remote-client`, `tproj-remote-host`, `tproj-respawn-guard`) against its seed and
writes their digest manifest. The GUI checks actual staged bytes, not only its
saved seed revision; mismatches trigger atomic re-extraction. The development
launcher verifies source/bundle/staged equality before retiring the previous GUI.
A failed verification rejects the replacement without stopping agent sessions.

Remote attachment panes bypass the generic pane-died respawn/reaper. The remote
client alone handles network recovery; normal exit stays stopped for explicit
Resume instead of replaying the original startup through a second supervisor.
# Remote pane artwork

Remote pane backgrounds can use mirrored image assets without a local checkout.
When the remote project path does not exist locally, the background resolver uses
`${XDG_CACHE_HOME:-$HOME/.cache}/tproj-pane-bg/remote/<sha256(remote-project-uri)>`
as its asset root, with the normal `.local/tproj-pane-bg/` image layout inside it.
The URI is the full `@project` value, including host. Keep copy provenance in the
image sidecars; copying existing artwork is not image generation. Removing a local
workspace entry need not remove this display-only cache. A missing remote cache
does not fall back to the local SSH client's unrelated working directory.
