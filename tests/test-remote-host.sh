#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
TMP=$(mktemp -d "${TMPDIR:-/tmp}/tproj-remote-host.XXXXXX")
SOCKET="tproj-remote-host-$RANDOM-$$"
cleanup() { tmux -L "$SOCKET" kill-server >/dev/null 2>&1 || true; rm -rf "$TMP"; }
trap cleanup EXIT
mkdir -p "$TMP/project" "$TMP/legacy" "$TMP/bin" "$TMP/home/bin"
# Exercise the actual host script with a companion fixture updater. Never use
# the production per-user updater locks or inspect/mutate live agent packages.
cp "$ROOT/bin/tproj-remote-host" "$TMP/bin/tproj-remote-host"
cat > "$TMP/bin/tproj-cli-update" <<'EOF'
#!/usr/bin/env bash
if [[ "$1" == --launch ]]; then exec sh -c "$2"; fi
npm update -g "$1"
EOF
chmod +x "$TMP/bin/tproj-remote-host" "$TMP/bin/tproj-cli-update"
cat > "$TMP/home/bin/tproj-msg-runtime" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$TMP/activation"
# Messaging activation failure must not prevent a remote workspace.
exit 2
EOF
chmod +x "$TMP/home/bin/tproj-msg-runtime"
cat > "$TMP/bin/claude" <<'EOF'
#!/usr/bin/env bash
while :; do sleep 1; done
EOF
cp "$TMP/bin/claude" "$TMP/bin/codex"
chmod +x "$TMP/bin/claude" "$TMP/bin/codex"
cat > "$TMP/bin/npm" <<EOF
#!/usr/bin/env bash
printf '%s\\n' "\$*" >> "$TMP/updates"
# A failed update must still launch the installed CLI.
exit 1
EOF
cat > "$TMP/bin/sign-codex" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "$TMP/bin/npm" "$TMP/bin/sign-codex"
export PATH="$TMP/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" TPROJ_TMUX_SOCKET="$SOCKET" HOME="$TMP/home"
run() { "$TMP/bin/tproj-remote-host" "$@"; }
tm() { tmux -L "$SOCKET" "$@"; }
wait_panes() {
  local session=$1
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    [[ $(tm list-panes -t "=$session:dev" -F '#{pane_id}' 2>/dev/null | wc -l) -eq 2 ]] && return
    sleep 0.1
  done
  return 1
}
# A daemon-backed tmux pane may start with a different PATH than the caller.
# CLI resolution alone is insufficient for env shebangs and child commands.
cat > "$TMP/bin/pane-shell" <<'EOF'
#!/bin/bash
export PATH=/usr/bin:/bin
exec /bin/bash "$@"
EOF
chmod +x "$TMP/bin/pane-shell"
tm new-session -d -s path-fixture '/bin/sleep 120'
tm set-option -g default-shell "$TMP/bin/pane-shell"
run register --path "$TMP/project" --alias demo
cc_session=$(run ensure --path "$TMP/project" --role cc)
cdx_session=$(run ensure --path "$TMP/project" --role cdx)
[[ $(tm show-options -v -t "=$cc_session" @tproj) == true ]]
[[ $(tm show-options -v -t "=$cdx_session" @tproj) == true ]]
[[ "$cc_session" != "$cdx_session" ]]
[[ $(grep -c '^activate$' "$TMP/activation") == 2 ]]
[[ $(tm show-options -t "$cc_session" -v status) == off ]]
[[ $(tm show-options -t "$cdx_session" -v status) == off ]]
[[ $(tm show-options -t "$cc_session" -v mouse) == on ]]
[[ $(tm show-options -t "$cdx_session" -v mouse) == on ]]
[[ $(run status --path "$TMP/project" --role cc) == running\|"$cc_session"\|* ]]
[[ $(run status --path "$TMP/project" --role cdx) == running\|"$cdx_session"\|* ]]
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  [[ -f "$TMP/updates" ]] && break
  sleep 0.1
done
[[ $(tm display-message -p -t "$cdx_session" '#{pane_start_command}') == *tproj-cli-update* ]]
[[ -f "$TMP/updates" && $(cat "$TMP/updates") == 'update -g @openai/codex' ]] || {
  tm capture-pane -p -t "$cdx_session"
  tm display-message -p -t "$cdx_session" '#{pane_start_command}'
  exit 1
}
[[ $(run ensure --path "$TMP/project" --role cdx) == "$cdx_session" ]]
[[ $(wc -l < "$TMP/updates" | tr -d ' ') == 1 ]] || exit 1
mkdir -p "$TMP/altbin"
ln -s "$TMP/bin/codex" "$TMP/altbin/codex"
PATH="$TMP/altbin:$PATH" run status --path "$TMP/project" --role cdx | grep -q "^running|$cdx_session|"
cc_pane=$(tm list-panes -t "=$cc_session:dev" -F '#{pane_id}')
cdx_pane=$(tm list-panes -t "=$cdx_session:dev" -F '#{pane_id}')
[[ $(tm show-options -pv -t "$cdx_pane" @orchestration_role) == solo-fallback ]]
[[ $(tm show-options -pv -t "$cdx_pane" @role_epoch) == 0 ]]
tm set-option -pu -t "$cdx_pane" @role_epoch
[[ $(run ensure --path "$TMP/project" --role cdx) == "$cdx_session" ]]
[[ $(tm show-options -pv -t "$cdx_pane" @role_epoch) == 0 ]]
# A dead pane retained for diagnostics is not a running agent. Explicit ensure
# restarts that pane using its saved command; recovery-only reattach never does.
tm set-option -w -t "$cdx_session:dev" remain-on-exit on
cat > "$TMP/bin/codex" <<EOF
#!/bin/bash
while [[ ! -f "$TMP/end-codex" ]]; do sleep 0.1; done
exit 0
EOF
tm respawn-pane -k -t "$cdx_pane" "$TMP/bin/codex" resume fixture-thread
ended_pid=$(tm display-message -t "$cdx_pane" -p '#{pane_pid}')
recorded_command=$(tm display-message -t "$cdx_pane" -p '#{pane_start_command}')
touch "$TMP/end-codex"
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  [[ $(tm display-message -t "$cdx_pane" -p '#{pane_dead}') == 1 ]] && break
  sleep 0.1
done
[[ $(tm display-message -t "$cdx_pane" -p '#{pane_dead}') == 1 ]]
[[ $(tm display-message -t "$cdx_pane" -p '#{pane_dead_status}') == 0 ]]
[[ $(run status --path "$TMP/project" --role cdx) == stopped\|"$cdx_session"\|- ]]
if run reattach --path "$TMP/project" --role cdx >/dev/null 2>&1; then exit 1; fi
[[ $(tm display-message -t "$cdx_pane" -p '#{pane_dead}') == 1 ]]
rm "$TMP/end-codex"
[[ $(run ensure --path "$TMP/project" --role cdx) == "$cdx_session" ]]
[[ $(tm display-message -t "$cdx_pane" -p '#{pane_dead}') == 0 ]]
[[ $(tm display-message -t "$cdx_pane" -p '#{pane_pid}') != "$ended_pid" ]]
[[ $(tm display-message -t "$cdx_pane" -p '#{pane_start_command}') == "$recorded_command" ]]
cc_pid=$(tm display-message -t "$cc_pane" -p '#{pane_pid}')
tm set-option -pt "$cc_pane" @role_epoch 7
tm set-option -pt "$cc_pane" @orchestration_role worker
mkdir -p "$HOME/.cache/tproj-model-role/$cc_session"
python3 - "$HOME/.cache/tproj-model-role/$cc_session/demo.cc.json" "$TMP/project" "$cc_session" "$cc_pid" <<'PY'
import json, subprocess, sys, time
file, project, session, pid = sys.argv[1:]
started = int(time.mktime(time.strptime(subprocess.check_output(['/bin/ps', '-p', pid, '-o', 'lstart='], text=True).strip(), '%a %b %d %H:%M:%S %Y')))
with open(file, 'w') as stream:
    json.dump(dict(alias='demo.cc', project=project, session=session, pid=int(pid), pid_start=started, role='worker', role_epoch=7), stream)
PY
identity=$(run identity --path "$TMP/project" --role cc)
[[ $(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["role_epoch"])' "$identity") == 7 ]]
[[ $(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["alias"])' "$identity") == demo.cc ]]
tm set-option -pt "$cc_pane" @role_epoch 8
if run identity --path "$TMP/project" --role cc >/dev/null 2>&1; then exit 1; fi
tm set-option -pt "$cc_pane" @role_epoch 7
[[ $(run list | tail -n 1) == *'|demo|'*'|running|running' ]]
[[ $(tm list-panes -t "=$cc_session:dev" -F '#{@role}|#{@alias}|#{@column}|#{@project}') == "claude-p1|demo|1|$TMP/project" ]]
[[ $(tm list-panes -t "=$cdx_session:dev" -F '#{@role}|#{@alias}|#{@column}|#{@project}') == "codex-p1|demo|1|$TMP/project" ]]
cc_pid_before=$(tm display-message -t "=$cc_session:dev" -p '#{pane_pid}')
cdx_pid_before=$(tm display-message -t "=$cdx_session:dev" -p '#{pane_pid}')
run register --path "$TMP/project" --alias renamed
[[ $(run list | tail -n 1) == *'|renamed|'*'|running|running' ]]
[[ $(tm display-message -t "=$cc_session:dev" -p '#{@alias}|#{pane_pid}') == "renamed|$cc_pid_before" ]]
[[ $(tm display-message -t "=$cdx_session:dev" -p '#{@alias}|#{pane_pid}') == "renamed|$cdx_pid_before" ]]
run register --path "$TMP/project" --alias demo
run unregister --path "$TMP/project"
tm has-session -t "=$cc_session"
run register --path "$TMP/project" --alias demo
[[ $(run stop --path "$TMP/project" --role cc) == stopped\|"$cc_session"\|- ]]
tm has-session -t "=$cdx_session"
run ensure --path "$TMP/project" --role cc >/dev/null

# Legacy migration moves live panes into the shared topology without changing PIDs.
run register --path "$TMP/legacy" --alias old
cc_legacy=$(bash -c 'printf "tproj-remote-cc-%s" "$(printf "cc\0%s" "$1" | shasum -a 256 | cut -c1-16)"' _ "$TMP/legacy")
cdx_legacy=$(bash -c 'printf "tproj-remote-cdx-%s" "$(printf "cdx\0%s" "$1" | shasum -a 256 | cut -c1-16)"' _ "$TMP/legacy")
tm new-session -d -s "$cc_legacy" -c "$TMP/legacy" "$TMP/bin/claude"
tm new-session -d -s "$cdx_legacy" -c "$TMP/legacy" "$TMP/bin/codex"
cc_pid=$(tm display-message -t "=$cc_legacy" -p '#{pane_pid}')
cdx_pid=$(tm display-message -t "=$cdx_legacy" -p '#{pane_pid}')
[[ $(run ensure --path "$TMP/legacy" --role cc) == "$cc_legacy" ]]
migrated=$(run migrate --path "$TMP/legacy")
wait_panes "$migrated"
[[ $(tm list-panes -t "=$migrated:dev" -F '#{@role}|#{pane_pid}' | sort) == "$(printf 'claude-p1|%s\ncodex-p1|%s' "$cc_pid" "$cdx_pid")" ]]
if tm has-session -t "=$cc_legacy" 2>/dev/null || tm has-session -t "=$cdx_legacy" 2>/dev/null; then exit 1; fi
if run migrate --path "$TMP/legacy" 2>/dev/null; then exit 1; fi
[[ $(run separate --path "$TMP/legacy") == "$cc_legacy|$cdx_legacy" ]]
[[ $(tm show-options -t "$cc_legacy" -v status) == off ]]
[[ $(tm show-options -t "$cdx_legacy" -v status) == off ]]
[[ $(tm show-options -t "$cc_legacy" -v mouse) == on ]]
[[ $(tm show-options -t "$cdx_legacy" -v mouse) == on ]]
[[ $(tm list-panes -t "=$cc_legacy" -F '#{pane_pid}') == "$cc_pid" ]]
[[ $(tm list-panes -t "=$cdx_legacy" -F '#{pane_pid}') == "$cdx_pid" ]]
if tm has-session -t "=$migrated" 2>/dev/null; then exit 1; fi

# A CLI exiting immediately must leave a failed pane even when the tmux
# default remains off. A reconnect must never replay that launch.
mkdir "$TMP/failing project"
cat > "$TMP/bin/claude" <<'EOF'
#!/bin/sh
printf 'fixture launch failed\n'
exit 17
EOF
failed_session=$(run ensure --fresh --path "$TMP/failing project" --role cc)
failed_pane=$(tm list-panes -t "=$failed_session:dev" -F '#{pane_id}')
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  [[ $(tm display-message -pt "$failed_pane" '#{pane_dead}') == 1 ]] && break
  sleep 0.1
done
[[ $(run status --path "$TMP/failing project" --role cc) == stopped\|"$failed_session"\|-\|exit=17 ]]
[[ $(run list | awk -F '|' -v p="$TMP/failing project" '$3==p {print $4}') == stopped ]]
if run reattach --path "$TMP/failing project" --role cc >/dev/null 2>&1; then exit 1; fi
[[ $(tm capture-pane -p -S - -t "$failed_pane") == *'fixture launch failed'* ]]
[[ $(run stop --path "$TMP/failing project" --role cc) == stopped\|"$failed_session"\|- ]]

# A new remote project uses the same managed Codex launch as local and GUI
# sessions. No per-project enrollment is needed.
mkdir -p "$TMP/bound" "$HOME/lib/tproj-msg-unified"
sed -e "s|/tmp/tproj-codex-launch-|$TMP/launch-|g" \
    -e "s|/tmp/tproj-cli-update-|$TMP/update-|g" \
    "$ROOT/bin/tproj-cli-update" > "$TMP/bin/tproj-cli-update"
cat > "$HOME/lib/tproj-msg-unified/tui_binding.py" <<'EOF'
import os
import pathlib
import sys

assert sys.argv[1] == "launch"
pathlib.Path("observed-launch").write_text(" ".join(sys.argv[3:]))
os.execv(sys.argv[2], sys.argv[2:])
EOF
run ensure --path "$TMP/bound" --role cdx >/dev/null
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  [[ -s "$TMP/bound/observed-launch" ]] && break
  sleep 0.1
done
[[ $(cat "$TMP/bound/observed-launch") == 'resume --last' ]]
printf 'PASS  remote host role sessions and live separation\n'
