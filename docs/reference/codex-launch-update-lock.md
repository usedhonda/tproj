# Managed Codex launch and update

Every new tproj Codex pane runs `npm update -g @openai/codex` before it
starts, whether or not other Codex panes are running. A running Codex keeps
the binary it already loaded; the next launch uses the new version. A
host-local per-user lock serializes these npm updates (and Claude Code's) so
parallel pane starts do not run npm at the same time. A failed update keeps
the installed version and the pane still starts.

`tproj-cli-update --launch '<shell command>'` runs the Codex command through
the MSG TUI binding when it is installed. `with_codex_update_prefix`, the
remote-host launcher and the GUI-generated local launcher run the update and
then this wrapper, with a command-availability fallback so an absent helper
does not prevent startup.

## Codex's built-in startup updater

On a host where tproj manages Codex updates, set the native user configuration
`check_for_update_on_startup = false` in `~/.codex/config.toml`. Otherwise
Codex can offer its own npm update after the managed launcher starts and exit
with a request to restart. Do not disable model, authentication, or permission
checks.

Reference: [Codex configuration](https://learn.chatgpt.com/docs/config-file/config-reference).
