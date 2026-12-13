# Managed Codex launch and update

`bin/tproj-cli-update @openai/codex` installs Codex side by side, one
directory per published version, under `~/.local/share/tproj/codex/<version>`
(`npm install -g --prefix`). It switches the `current` symlink only after the
new version's `bin/codex` is complete. A running Codex keeps executing the
files of its own version directory, so an update never needs every Codex pane
to exit first. Other version directories are removed only when no process
command line refers to them; if process inspection fails they are kept.

A host-local per-user update lock serializes npm work and signing commands for
both agents. A crashed helper's npm child keeps the inherited lock until it
exits. Claude Code still uses `npm update -g @anthropic-ai/claude-code`.

`tproj-cli-update --launch '<shell command>'` puts the resolved `current`
version's `bin` first on `PATH`, so the launch and the MSG TUI binding use the
newest complete install. Without a side-by-side install it uses the existing
`PATH` Codex. A failed or unavailable update keeps the previous version.

`with_codex_update_prefix`, the remote-host launcher, and the GUI-generated
local launcher run the update and then the launch wrapper, with a
command-availability fallback so an absent helper does not prevent startup.
A plain `codex` typed outside these launchers still uses the `PATH` install.

## Codex's built-in startup updater

On a host where tproj centrally manages Codex updates, set the native user
configuration `check_for_update_on_startup = false` in `~/.codex/config.toml`.
Otherwise Codex can offer its own npm update after the managed launcher starts
and exit with a request to restart. The setting disables only Codex's startup
update check; tproj's update path remains enabled. Do not disable model,
authentication, or permission checks. Existing running clients are not
restarted by changing this setting.

Reference: [Codex configuration](https://learn.chatgpt.com/docs/config-file/config-reference).
