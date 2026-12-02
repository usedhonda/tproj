---
name: project-migrate
description: Move an existing tproj project to another registered host, preserving development work and checking runtime dependencies, MSG routing, background workers, and artwork before declaring the move complete. Use for a project host migration, not a CC/Cdx conversation handoff.
---

# Project migration

Treat migration as several independent cutovers. A copied directory or a running
terminal does not prove working authentication, messaging, or background jobs.
Use the existing host and runtime APIs; do not create agents or delegate work
unless explicitly requested.

## Inventory and preserve

- Confirm both host identities and physical paths. Identical logical paths may
  resolve to different volumes or machines.
- Record the project ID, alias, source/destination directory registrations,
  workspace location, active CC/Cdx processes, and actual development worktrees.
- Resolve the actual active development branch/worktree from current state and
  its handoff. A present root checkout may be stale; distinguish development
  checkouts from a separate deployed runtime. Compare both requested platforms
  with the existing owner catalog before creating sessions. Reuse the intended
  existing pair; do not create a second root/worktree pair under the same alias.
- Preserve dirty files, untracked work, branches, ignored project data, and
  handoff notes. Coordinate concurrent writes with existing project participants.
  Never commit another participant's unfinished work merely to transport it.
- Identify processes outside the panes: workers, schedulers, listeners, and their
  manifests. Closing a pane does not necessarily stop them.
- Check destination capacity and dependencies. Use actual CLI paths and versions;
  do not assume a successful shell login supplies the agents' noninteractive PATH.

## Stage and verify

- Transfer over the existing approved connection. Keep the source intact and
  avoid deletion flags. Do not send private project data to third-party storage.
- Wait for a successful transfer exit before installing from the copied project
  or checking its entrypoints. Partial directory presence is not transfer
  completion. If source writes continued, synchronize the changed files and
  recheck only the affected snapshot before cutover.
- Recreate virtual environments and platform-dependent dependencies rather than
  assuming copied executables work. Preserve required versions when available.
- Check symlinks, worktree Git pointers, external file references, and private
  runtime paths. Do not copy host-wide login credentials or native identities.
  Verify destination authentication through its normal login path. Inventory
  Python/Bun/Node, external CLI checkouts, cloud CLIs and their account bindings;
  executable presence does not prove a usable login. Treat copied host-local
  binding/lock/worker state as historical data, not a current owner assertion.
- Compare Git HEAD and content of tracked, dirty, and new development files.
  Preserve private state separately; a root-worktree comparison does not certify
  every ignored data file or database consistency.
- Publish MSG as the complete canonical unified runtime bundle, verify the
  code-only installer's check on each affected host, and reload affected owner
  services when required. Do not leave function-level hotfixes mixed with an
  older installed cohort. Preserve code rollback and durable runtime state.
- Initialize each required MCP and list its tools. Make one representative
  read-only application call. Health or tool enumeration alone is insufficient.
- Save a migration note on both hosts with verified layers, unresolved items,
  existing business handoff, and a compatible recovery path.

## Cut over all consumers

1. Register the project in the destination owner catalog and workspace. Change
   the client workspace through the shared writer lock and atomic replacement;
   preserve unrelated fields and the user's automatic-start preference. Read
   back the complete workspace, not just the edited row: an empty startup
   selection can make the CLI reject startup. Report that condition rather than
   enabling unrelated projects. Keep these distinct: local agents, local remote
   attachments, and remote owner sessions. Disabling an attachment must not stop
   the owner session; closing a local view is not remote shutdown. Verify the
   destination owner catalog includes both CC and Cdx when the project uses a pair.
2. Start CC and Cdx through the canonical remote-host helper. Check current
   command syntax: registering an alias and ensuring a role are separate calls.
   Explicitly surface initial project trust or login prompts; do not call a pane
   waiting at such a prompt operational. A new host does not inherit the source
   native conversation merely because files were copied. Use a fresh conversation
   or an explicitly verified same-project resume ID; do not resume an unrelated
   host-global last conversation. Keep the business handoff accessible to either
   platform, even if notification fails.
3. **Move MSG ownership, not just the workspace path.** Preserve the project ID
   and participant addresses. Use the authenticated directory management API
   with its current revision on affected owner/cache hosts. Never edit the Hub
   database directly. Verify both project and participant owner fields. Recheck
   through the normal directory consumer after Host refresh, so an automatic
   registration cannot silently restore the old owner. Do not leave a switched
   launch destination with MSG still pointing at the source as a completed move.
4. Let the destination Host discover the actual live agents. Verify current
   native authentication; a pane tag, copied marker, or guessed native ID is not
   identity evidence. `--session` denotes the actual tmux session when explicit
   selectors are needed, not the native thread ID.
5. Preserve old messages and endpoints. Retire old process records only through
   the owning API with the required lifecycle evidence; do not declare a live
   source process dead. For cached records on another Hub, check PID and process
   start time on the endpoint's original host, not against an unrelated same-PID
   process on the destination. Use the original owner's authenticated retirement
   evidence; do not remove a record based only on an old heartbeat. A live record
   replacement needs its own authenticated continuity/selection evidence.
   Moving directory ownership does not migrate old inbox
   contents or grant a new native conversation historical access.
6. Send one identified test message to each migrated platform and obtain its
   actual reply, linked to the original ID. Have the receiver confirm its own
   current authentication. A ready target can still fail presentation when its
   registered endpoint has no usable pane/native consumer. Verify the actual
   receiving conversation; process ancestry alone cannot identify the native
   conversation displayed by a shared app-server. Confirm the reply sender,
   original-ID linkage and body; ACK only after actual reading.
   Preserve failed/unknown submission IDs; reconcile or
   retry that ID only when a changed state makes the retry justified. Do not
   resend business requests as tests.
7. Transfer a background worker only after destination dependencies and login
   are ready: identify and stop the exact source instance, then start one owner
   instance and verify its actual result. Never run two schedulers against the
   same production state just to test the move.
8. Copy existing CC/Cdx artwork and sidecars. Populate the client remote artwork
   cache keyed by the full remote project URI so source cleanup cannot erase it.
   Run the canonical background sync and inspect both pane image references.
   Do not regenerate artwork unless requested; reference correctness is not
   proof of displayed pixels. Check the newly attached panes' remote project
   tags: an initial snapshot can still resolve the SSH client's temporary cwd
   and choose a generic fallback even though the correct assets are present.

## Completion

Report separately: files preserved; workspace/catalog switched; agents running;
MCP/application checks; authentication; MSG actual round trips; single-worker
handover; artwork references and visible verification. Label pending layers.
After a repair, resume the interrupted authorized business communication: an
unsent request gets its first send; an existing submission retains its ID. A
probe reply alone does not close that communication.
Do not say migration is complete while MSG still routes to the old host or a
required login/worker cutover remains pending. Keep the source until its cleanup
is explicitly authorized. Commit only migration-tooling changes belonging to
this task; machine-specific configuration and evidence stay private.
