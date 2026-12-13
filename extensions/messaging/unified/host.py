"""Local caller-bound mailbox adapter. No GUI or agent lifecycle ownership."""
from __future__ import annotations
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import re
import shlex
import sys
import socket
import sqlite3
import stat
import subprocess
import time
import uuid
from urllib.parse import quote

from identity import (IdentityError, adopt_native_conversation, bind_caller, discover_endpoints, discover_tmux_endpoints,
                      peer_credentials, same_live_process_family)
from protocol import HubError, success, failure, resource_error, NATIVE_CONTEXT_LIMIT
from receipt import normalize_prompt, codex_transcript_presented

HOST_BACKEND_VERSION = 15
WIRE_LIMIT = 262144


def role_display_hint(project_path):
    """Optional project-file access must not stall identity refresh or delivery."""
    try:
        result = subprocess.run(
            [sys.executable, '-c',
             'import sys; f=open(sys.argv[1], "rb"); sys.stdout.buffer.write(f.read(4097))',
             str(Path(project_path) / '.local/role-mode.json')],
            capture_output=True, timeout=1)
        if result.returncode or len(result.stdout) > 4096:
            return None
        mode = json.loads(result.stdout)
        return mode.get('main') if isinstance(mode, dict) and mode.get('main') in ('cc', 'cdx') else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def load_config_snapshot(path, strict=False):
    """Validate and read the same opened private configuration object."""
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0))
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_mode & 0o022 or before.st_size > WIRE_LIMIT):
            raise ValueError('unsafe snapshot')
        with os.fdopen(fd, 'rb') as stream:
            fd = None
            raw = stream.read(WIRE_LIMIT + 1)
            after = os.fstat(stream.fileno())
        if (len(raw) > WIRE_LIMIT or (before.st_size, before.st_mtime_ns) !=
                (after.st_size, after.st_mtime_ns)):
            raise ValueError('unstable snapshot')
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError('invalid snapshot')
        if strict:
            required = ('journal', 'socket', 'hub_socket', 'host_id', 'host_token')
            if any(not isinstance(value.get(key), str) or not value[key] for key in required):
                raise ValueError('incomplete snapshot')
        return value
    except (OSError, ValueError, UnicodeError) as exc:
        raise HubError('configuration_error', 'host configuration snapshot unavailable') from exc
    finally:
        if fd is not None:
            os.close(fd)


def policy_scope(cfg):
    scope = cfg.get('allowed_addresses')
    if (not isinstance(scope, list) or any(not isinstance(x, str) or not x
            or x in ('cc', 'cdx') or any(c.isspace() or ord(c) < 32 for c in x)
            or '/' in x for x in scope) or len(set(scope)) != len(scope)):
        raise HubError('configuration_error', 'service outbound policy unavailable')
    return sorted(scope)


def policy_revision(scope):
    return hashlib.sha256(json.dumps(scope, ensure_ascii=False,
                                    separators=(',', ':')).encode()).hexdigest()


def paste_parts(platform, header, body):
    # Codex paste coalescing replaces preceding literal keystrokes; Claude's
    # pasted_content wrapper instead hides the role marker if it is pasted.
    return ('', header + body) if platform == 'cdx' else (header, body)


def rpc(path, request, timeout=55):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall((json.dumps(request, ensure_ascii=False) + '\n').encode())
        with sock.makefile('rb') as stream:
            raw = stream.readline(WIRE_LIMIT + 1)
        if len(raw) > WIRE_LIMIT or not raw.endswith(b'\n'):
            raise HubError('unavailable', 'invalid hub response')
        response = json.loads(raw)
        if not response.get('ok'):
            error = response.get('error', {})
            raise HubError(error.get('code', 'unavailable'), error.get('message', 'hub unavailable'),
                           error.get('details') if isinstance(error.get('details'), dict) else None)
        return response.get('result')


class Host:
    def __init__(self, config, recover=True, read_only=False):
        self.config = config
        self.read_only = bool(read_only)
        self.endpoints = []
        self.refreshed = 0
        self.claim_sequences = {}
        self.native_publisher = None
        self._journal_needs_reopen = False
        try:
            if self.read_only:
                self.db = sqlite3.connect('file:' + quote(str(config['journal']), safe='/') + '?mode=ro', uri=True)
            else:
                self.db = sqlite3.connect(config['journal'])
        except (OSError, sqlite3.Error) as exc:
            classified = resource_error(exc, 'local_persistence')
            raise classified or HubError('unavailable', 'host journal unavailable') from None
        self.db.row_factory = sqlite3.Row
        if not self.read_only:
            self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS deliveries(message_id TEXT PRIMARY KEY, endpoint_id TEXT NOT NULL,
        envelope TEXT NOT NULL, state TEXT NOT NULL, prompt_hash TEXT, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS submissions(message_id TEXT PRIMARY KEY, endpoint_id TEXT NOT NULL,
        envelope TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS delivery_diagnostics(message_id TEXT PRIMARY KEY, reason TEXT NOT NULL);''')
            from submission_queue import init_schema
            init_schema(self.db)
        # A process exit in the injection window must never trigger another injection.
        if recover and not self.read_only:
            from submission_queue import hold_interrupted
            hold_interrupted(self.db)
            self.db.execute("INSERT OR REPLACE INTO delivery_diagnostics SELECT message_id,'adapter_interrupted' FROM deliveries WHERE state='dispatching'")
            self.db.execute("UPDATE deliveries SET state='uncertain' WHERE state='dispatching'")
            self.db.commit()

    def mark_uncertain(self, message_id, reason):
        if reason not in ('receipt_timeout','dispatch_error','adapter_interrupted'):
            raise ValueError('invalid uncertainty classification')
        self.db.execute("UPDATE deliveries SET state='uncertain' WHERE message_id=?", (message_id,))
        self.db.execute('INSERT OR REPLACE INTO delivery_diagnostics VALUES(?,?)',(message_id,reason))
        self.db.commit()

    def hub(self, op, **args):
        return rpc(self.config['hub_socket'], dict(args, op=op,
                   host_id=self.config['host_id'], host_token=self.config['host_token']))

    def refresh(self):
        """Refresh discovery under a per-journal lock to serialize retirement."""
        lock_path = str(self.config['journal']) + '.identity.lock'
        with open(lock_path, 'a+', encoding='utf-8') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                return self._refresh_unlocked()
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _attest_discovered_native(self, ep):
        """Pin a receive-only live native before any caller or publication.

        This is same-user header/process correlation, not provider authenticity
        or a new delivery/approval grant. Existing immutable labels win.
        """
        if (ep.get('platform') != 'cdx'
                or ('native_queue_scope' not in self.config
                    and (self.config.get('native_queue_enabled') is True)
                    != (self.config.get('native_consumer_enabled') is True))):
            return
        rows = self.hub('diagnostic_identity', endpoint_ids=[ep['endpoint_id']]).get('endpoint_native', [])
        if any(row['endpoint_id'] == ep['endpoint_id'] for row in rows):
            return  # Immutable for this registered process; only prove new endpoints.
        ids = {ep[k] for k in ('thread_id', 'session_id') if ep.get(k)}
        if not ids:
            from identity import observe_tui_native
            ids = {observe_tui_native(ep)['thread_id']}
        if len(ids) != 1:
            return
        nid = next(iter(ids))
        if not isinstance(nid, str) or not re.fullmatch(r'[0-9a-fA-F-]{36}', nid):
            return
        kind = 'session_id' if ep.get('session_id') and not ep.get('thread_id') else 'thread_id'
        native = dict(endpoint_id=ep['endpoint_id'], native_kind=kind, native_id=nid)
        from native_consumer import _native_path
        _native_path(ep, native)
        from identity import _process_info
        process = _process_info(int(ep['pid']))
        if (not isinstance(process, dict) or process.get('uid') != os.getuid()
                or type(process.get('pid_start')) is not int or process['pid_start'] <= 0
                or str(process['pid_start']) != str(ep.get('pid_start'))
                or not any(token in str(process.get('command', '')).lower() for token in ('codex', 'openai'))):
            raise HubError('identity_rejected', 'discovered process incarnation changed')
        from tui_binding import relay_path
        foreground = bool(ep.get('pane') and (relay_path(process['command'])
                          or not (ep.get('thread_id') or ep.get('session_id'))))
        if foreground:
            from identity import observe_tui_native
            if observe_tui_native(ep)['thread_id'] != nid:
                raise HubError('identity_rejected', 'terminal changed during attestation')
        self.hub('native_attest', **native, observed_header=True, foreground=foreground)

    def _handoff_dead_native(self, old, discovered, proof):
        """Owner-service-only continuity; True means do not legacy-retire old.

        No public Host operation forwards death claims. Missing/unknown proof
        holds the established native owner for the next normal refresh tick.
        """
        if (self.config.get('native_queue_enabled') is not True
                or self.config.get('native_consumer_enabled') is not True
                or old.get('platform') != 'cdx'):
            return False
        rows = self.hub('diagnostic_identity', endpoint_ids=[old['endpoint_id']]).get('endpoint_native', [])
        markers = [r for r in rows if r.get('endpoint_id') == old['endpoint_id']]
        if len(markers) != 1:
            return False  # No established native lineage: existing legacy retirement.
        prior = markers[0]
        if 'native_queue_scope' in self.config:
            from native_consumer import configured_queue_thread
            if prior['native_id'] != configured_queue_thread(self.config, old):
                return False
        candidates = [ep for ep in discovered if ep['endpoint_id'] != old['endpoint_id']
                      and bool(ep.get('pane')) == bool(old.get('pane'))
                      and all(ep.get(k) == old.get(k) for k in ('host_id', 'participant_id', 'platform'))]
        if not candidates:
            return False  # Retirement keeps attested mailbox originals available.
        if len(candidates) != 1:
            return True
        new = candidates[0]
        ids = {str(new[k]) for k in ('thread_id', 'session_id') if new.get(k)
               and re.fullmatch(r'[0-9a-fA-F-]{36}', str(new[k]))}
        if not ids:
            from identity import observe_tui_native
            ids = {observe_tui_native(new)['thread_id']}
        if len(ids) != 1:
            return True
        nid = next(iter(ids))
        native = dict(endpoint_id=new['endpoint_id'], native_kind=prior['native_kind'], native_id=nid)
        from native_consumer import _native_path
        _native_path(new, native)  # New record/header, never borrowed from old owner.
        from identity import _process_info
        current = _process_info(int(new['pid']))
        if (not isinstance(current, dict) or current.get('uid') != os.getuid() or type(current.get('pid_start')) is not int
                or str(current['pid_start']) != str(new.get('pid_start'))
                or not any(token in str(current.get('command', '')).lower() for token in ('codex', 'openai'))):
            raise HubError('identity_rejected', 'replacement process incarnation changed')
        if nid != prior['native_id']:
            return False  # Independently verified different native cannot inherit originals.
        foreground = bool(new.get('pane') and not (new.get('thread_id') or new.get('session_id')))
        self.hub('native_attest', **native, observed_header=True, foreground=foreground)
        self.hub('native_handoff', old_endpoint=old['endpoint_id'], new_endpoint=new['endpoint_id'],
                 old_incarnation=old['incarnation'], new_incarnation=new['incarnation'],
                 native_kind=native['native_kind'], native_id=nid, dead_owner=proof)
        return True

    def _switch_verified_terminal(self, ep):
        if ep['platform'] != 'cdx' or not ep.get('pane'):
            return False
        from identity import _process_info, observe_tui_native
        from tui_binding import relay_path
        process = _process_info(int(ep['pid']))
        if not process or not relay_path(process.get('command', '')):
            return False
        rows = self.hub('diagnostic_identity', endpoint_ids=[ep['endpoint_id']]).get('endpoint_native', [])
        if len(rows) != 1:
            return False
        thread = observe_tui_native(ep)['thread_id']
        if thread == rows[0]['native_id']:
            return False
        from native_consumer import _native_path
        _native_path(ep, dict(endpoint_id=ep['endpoint_id'], native_kind='thread_id', native_id=thread))
        if observe_tui_native(ep)['thread_id'] != thread:
            return False
        result = self.hub('native_terminal_switch', old_endpoint=ep['endpoint_id'],
                          old_incarnation=ep['incarnation'], old_native_id=rows[0]['native_id'],
                          native_id=thread, directory_profile=ep.get('directory_profile'))
        ep.update(endpoint_id=result['endpoint_id'], incarnation=result['incarnation'], thread_id=thread)
        ep.pop('session_id', None)
        return True

    def _refresh_unlocked(self):
        directory = self.hub('directory_list')
        # Snapshot active identities before discovery.  A standalone tmux
        # endpoint may be replaced by a registry record for a child process;
        # preserve the original immutable endpoint ID when live lineage proves
        # this is the same process family.
        previous = self.hub('endpoints_list', active_only=True)['endpoints']
        discovered = discover_endpoints(self.config.get('registry', str(Path.home()/'.cache/tproj-model-role')),
                                        self.config['host_id'], directory['projects'])
        # Public standalone installs may have no model-role registry. Keep
        # registered identities authoritative and fill only unmatched panes.
        observation = Path(str(self.config['journal']) + '.tmux-server')
        discovered.extend(discover_tmux_endpoints(self.config['host_id'], directory['projects'],
                                                   discovered, tmux_observation=observation))
        active_previous = [ep for ep in previous if not ep['retired']]
        reconciled = []
        ambiguous_participants = set()
        switched = set()
        for ep in discovered:
            matches = [old for old in active_previous if same_live_process_family(old, ep)]
            if len(matches) > 1:
                ambiguous_participants.add(ep['participant_id'])
                continue
            if matches:
                old = matches[0]
                # Keep the old endpoint's immutable binding while retaining
                # descriptive fields from the fresh registry observation.
                merged = dict(ep)
                merged.update({key: old[key] for key in
                               ('endpoint_id', 'host_id', 'participant_id', 'session', 'pane',
                                'pid', 'pid_start', 'runtime_id', 'platform')})
                merged['pid_start'] = int(old['pid_start'])
                merged['incarnation'] = old.get('incarnation')
                merged['observed_runtime_id'] = ep.get('runtime_id')
                try:
                    if self._switch_verified_terminal(merged):
                        switched.add(old['endpoint_id'])
                except (HubError, IdentityError, OSError, ValueError, KeyError, TypeError):
                    # An unknown transition does not transfer existing mail.
                    # The next refresh reads the authoritative active endpoint.
                    pass
                reconciled.append(merged)
            else:
                reconciled.append(ep)
        discovered = reconciled
        discovered_ids = {ep['endpoint_id'] for ep in discovered}
        registered_endpoints = []
        for ep in discovered:
            profile = dict(ep.get('directory_profile') or {})
            main_side = role_display_hint(ep['project_path'])
            if main_side:
                profile['main_side'] = main_side
            ep['directory_profile'] = profile
            try:
                registered = self.hub('endpoint_register', **ep)
            except HubError as exc:
                if exc.code not in ('stale_session', 'identity_rejected'):
                    raise
                # A retired or conflicting identity stays rejected, but cannot
                # poison discovery and authentication for independent live
                # participants (one bad pane must not stop every heartbeat).
                continue
            if (registered.get('endpoint_id') != ep['endpoint_id'] or
                    not isinstance(registered.get('incarnation'), str) or not registered['incarnation']):
                raise HubError('identity_rejected', 'hub did not confirm endpoint incarnation')
            # Registry/process evidence authenticates the caller; the hub alone
            # issues the durable incarnation used by formal task fences.
            ep['incarnation'] = registered['incarnation']
            # A distinct previous owner chooses the inherited immutable kind
            # only after continuity is proven. Pre-pinning a fresh thread label
            # here can conflict with that owner's equal session label.
            if not any(old['endpoint_id'] not in discovered_ids
                       and bool(old['pane']) == bool(ep.get('pane'))
                       and all(old.get(k) == ep.get(k) for k in ('host_id', 'participant_id', 'platform'))
                       for old in active_previous):
                try:
                    self._attest_discovered_native(ep)
                except (HubError, IdentityError, OSError, ValueError, KeyError, TypeError):
                    # Optional native proof cannot break core registration.
                    # Native delivery still requires its independent binding.
                    pass
            registered_endpoints.append(ep)
        discovered = registered_endpoints
        # A disappeared process is not inferred from an alias. Retire only after
        # a matching participant has a proven different live incarnation.
        live_ids = {ep['endpoint_id'] for ep in discovered}
        live_participants = {ep['participant_id'] for ep in discovered}
        for ep in previous:
            if (ep['endpoint_id'] in live_ids or ep['endpoint_id'] in switched or ep['retired']
                    or ep.get('platform') not in ('cc', 'cdx')
                    or ep['participant_id'] in ambiguous_participants):
                continue
            # Another process for this participant does not prove this native
            # owner disappeared. Fence retirement with the old PID incarnation.
            from identity import _process_info
            try:
                current = _process_info(int(ep['pid']))
            except (IdentityError, OSError, ValueError, KeyError, TypeError):
                current = None
            absent = False
            proof = {k: ep.get(k) for k in ('endpoint_id', 'incarnation', 'pid', 'pid_start')}
            if current is None:
                try: os.kill(int(ep['pid']), 0)
                except ProcessLookupError:
                    absent = True
                    proof['reason'] = 'pid_absent'
                except (OSError, ValueError, TypeError): pass
            elif (type(current.get('pid_start')) is int and current['pid_start'] > 0
                  and str(current['pid_start']) != str(ep.get('pid_start'))):
                absent = True
                proof.update(reason='pid_start_changed', observed_pid_start=current['pid_start'])
            if (not absent and current and ep.get('pane') and current.get('uid') == os.getuid()
                    and str(current.get('pid_start')) == str(ep.get('pid_start'))):
                try:
                    argv = shlex.split(current.get('command', ''))
                    if len(argv) > 2 and Path(argv[0]).name in {'sh', 'bash', 'zsh'} and argv[1] == '-c':
                        for candidate in discovered:
                            if not all(candidate.get(k) == ep.get(k) for k in
                                       ('host_id', 'participant_id', 'platform', 'session', 'pane')):
                                continue
                            child = _process_info(int(candidate['pid']))
                            if (child.get('ppid') == int(ep['pid']) and child.get('uid') == os.getuid()
                                    and str(child.get('pid_start')) == str(candidate['pid_start'])):
                                self.hub('endpoint_discard_launcher', endpoint_id=ep['endpoint_id'],
                                         incarnation=ep['incarnation'])
                                break
                        continue
                except (HubError, IdentityError, OSError, ValueError, KeyError, TypeError):
                    continue
            if absent:
                try:
                    if self._handoff_dead_native(ep, discovered, proof):
                        continue
                except (HubError, IdentityError, OSError, ValueError, KeyError, TypeError):
                    # A failed/unknown continuity operation never authorizes
                    # destructive retirement or legacy delivery fallback.
                    continue
                self.hub('endpoint_retire', endpoint_id=ep['endpoint_id'], preserve_mailbox=True)
            elif (ep['participant_id'] in live_participants and current
                    and current.get('uid') == os.getuid()
                    and any(token in str(current.get('command', '')).lower() for token in
                            (('claude', 'anthropic') if ep['platform'] == 'cc' else ('codex', 'openai')))
                    and same_live_process_family(ep, ep)):
                # Project/address fields also carry routing and diagnostic
                # authority. Preserve the entire old binding, not fresh metadata.
                discovered.append(dict(ep))
        self.endpoints = discovered
        self.refreshed = time.monotonic()

    def caller(self, pid, uid, req):
        if not self.endpoints or time.monotonic() - self.refreshed >= 10:
            self.refresh()
        try:
            endpoints = [dict(e) for e in self.endpoints]
            try:
                identity = self.hub('diagnostic_identity', active_only=True)
            except HubError as exc:
                if exc.code != 'unknown_op': raise
                identity = {}
            markers = {r['endpoint_id']: r for r in identity.get('endpoint_native', [])}
            for item in endpoints:
                marker = markers.get(item['endpoint_id'])
                if marker:
                    item[marker['native_kind']] = marker['native_id']
            # A direct TUI caller's ancestry can select its existing process
            # before catalog adoption. A shared app-server still needs exact
            # native context and follows the original fail-closed path.
            try:
                direct = bind_caller(pid, uid, endpoints, session=req.get('session'),
                                     claimed_alias=req.get('as'))
            except IdentityError:
                direct = None
            if direct and req.get('conversation'):
                narrowed = adopt_native_conversation([direct], req['conversation'])
                endpoints = [narrowed[0] if e['endpoint_id'] == direct['endpoint_id'] else e for e in endpoints]
            else:
                endpoints = adopt_native_conversation(endpoints, req.get('conversation') or {})
            ep = bind_caller(pid, uid, endpoints, session=req.get('session'),
                             claimed_alias=req.get('as'), conversation=req.get('conversation'))
            if req.get('conversation') and (ep.get('thread_id') or ep.get('session_id')):
                from identity import _conversation_matches
                if not _conversation_matches(ep, req['conversation']):
                    if not direct or direct['endpoint_id'] != ep['endpoint_id']:
                        raise IdentityError('current native context conflicts with immutable endpoint')
                    # The caller is this pane's own process (ancestry-bound).
                    # A new conversation in the same process (Codex /new or
                    # /clear) is still the same sender; keep the recorded
                    # native marker and do not reject the process owner.
                    return ep
            # Native fields come from authenticated registry/catalog adoption,
            # not the public request's selectors. Persist before any messaging.
            kind = 'thread_id' if ep.get('thread_id') else 'session_id'
            if ep.get('thread_id') and ep.get('thread_id') == ep.get('session_id'):
                # Catalog adoption can add a thread label to an already-attested
                # equal session ID. Keep that endpoint's immutable label; this
                # is not permission to replace its native identity.
                try:
                    identity = self.hub('diagnostic_identity', active_only=True)
                    marker = next((row for row in identity.get('endpoint_native', [])
                                   if row.get('endpoint_id') == ep['endpoint_id']), None)
                    if (marker and marker.get('native_kind') in ('thread_id', 'session_id')
                            and marker.get('native_id') == ep['thread_id']):
                        kind = marker['native_kind']
                except HubError as exc:
                    if exc.code != 'unknown_op':
                        raise
            if ep.get(kind):
                try:
                    self.hub('native_attest', endpoint_id=ep['endpoint_id'],
                             native_kind=kind, native_id=ep[kind])
                except HubError as exc:
                    # Optional continuity cannot break normal native messaging
                    # during a host-first upgrade against an older hub.
                    if exc.code != 'unknown_op':
                        raise
            return ep
        except IdentityError as exc:
            selector = req.get('as')
            if (req.get('op') == 'doctor' and str(exc) == 'agent ancestor absent'
                    and isinstance(selector, str) and re.fullmatch(r'[A-Za-z0-9_-]+\.(cc|cdx)', selector)):
                try:
                    snapshot = self.hub('directory_all')
                except HubError:
                    snapshot = {}
                alias = selector.rsplit('.', 1)[0]
                owners = {p['host_id'] for p in snapshot.get('projects', []) if p.get('alias') == alias}
                if len(owners) == 1 and self.config['host_id'] not in owners:
                    raise HubError('project_owner_mismatch',
                                   'project MSG owner is another host; verify the directory cutover') from exc
            raise HubError('identity_rejected', str(exc)) from exc

    def recipient_operation(self, ep, req):
        """Explicit local management, not a service or peer-body authority."""
        from recipient import CAPABILITY
        caps = self.hub('messaging_capabilities')
        if CAPABILITY not in caps.get('capabilities', []):
            raise HubError('unsupported', 'recipient owner backend requires upgrade')
        if req['op'] in ('recipient_list', 'recipient_select'):
            from identity import observe_tui_native, _process_info
            self.refresh()
            directory = self.hub('directory_list')
            paths = {p['project_id']: p['path'] for p in directory.get('projects', [])}
            for candidate in self.endpoints:
                if candidate.get('platform') != 'cdx' or not candidate.get('pane'):
                    continue
                if candidate.get('address') != req.get('target'):
                    continue
                candidate = dict(candidate)
                candidate.setdefault('project_path', paths.get(candidate['participant_id'].rsplit(':', 1)[0]))
                try:
                    old = self.hub('diagnostic_identity', endpoint_ids=[candidate['endpoint_id']])
                    markers = old.get('endpoint_native', [])
                    try:
                        native = observe_tui_native(candidate)
                    except IdentityError:
                        if len(markers) != 1:
                            continue
                        # An already caller-attested immutable incarnation is
                        # also admissible when its exact CLI header is present.
                        from native_consumer import _native_path
                        _native_path(candidate, markers[0])
                        native = {'thread_id': markers[0]['native_id']}
                    kind = markers[0]['native_kind'] if len(markers) == 1 else 'thread_id'
                    self.hub('native_attest', endpoint_id=candidate['endpoint_id'],
                             native_kind=kind, native_id=native['thread_id'])
                    current = _process_info(int(candidate['pid']))
                    if (str(current['pid_start']) != str(candidate['pid_start'])
                            or current.get('uid') != os.getuid()
                            or not any(n in str(current.get('command', '')).lower() for n in ('codex', 'openai'))):
                        continue
                    self.hub('recipient_observe', observed_endpoint=candidate['endpoint_id'])
                except (IdentityError, HubError, OSError, ValueError, KeyError, TypeError):
                    continue
        fields = {k: req[k] for k in ('target', 'path', 'candidate', 'expected_revision', 'operation_id',
                  'message_id', 'grant_id', 'ttl_sec', 'allow_read', 'allow_reply', 'submission_id', 'body') if k in req}
        return self.hub(req['op'], actor_endpoint=ep.get('endpoint_id'),
                        **({'actor_operator': ep['operator']} if 'operator' in ep else {}), **fields)

    def caller_read_only(self, pid, uid, req):
        """Bind a live caller to persisted endpoint/native evidence without writes."""
        if uid != os.getuid():
            raise HubError('identity_rejected', 'local UID mismatch')
        identity = self.hub('diagnostic_identity', active_only=True)
        saved = identity.get('endpoints', [])
        projects = identity.get('projects', [])
        discovered = discover_endpoints(self.config.get('registry', str(Path.home()/'.cache/tproj-model-role')),
                                        self.config['host_id'], projects)
        discovered.extend(discover_tmux_endpoints(self.config['host_id'], projects, discovered))
        active = [ep for ep in saved if not ep.get('retired')]
        reconciled = []
        for live in discovered:
            matches = [old for old in active if same_live_process_family(old, live)]
            if len(matches) == 1:
                merged = dict(live)
                merged.update({key: matches[0].get(key) for key in
                               ('endpoint_id', 'host_id', 'participant_id', 'session', 'pane',
                                'pid', 'pid_start', 'runtime_id', 'platform', 'incarnation')})
                merged['pid_start'] = int(matches[0]['pid_start'])
                reconciled.append(merged)
        native = {row['endpoint_id']: row for row in identity.get('endpoint_native', [])}
        for ep in reconciled:
            marker = native.get(ep['endpoint_id'])
            if marker:
                ep[marker['native_kind']] = marker['native_id']
        try:
            endpoints = adopt_native_conversation(reconciled, req.get('conversation') or {})
            return bind_caller(pid, uid, endpoints, session=req.get('session'),
                               claimed_alias=req.get('as'), conversation=req.get('conversation'))
        except IdentityError as exc:
            raise HubError('identity_rejected', str(exc)) from exc

    def _service_binding(self, req):
        """Return (stable service identity, config) without alias inference.

        ``service`` is the legacy OpenClaw singleton.  New deployments use a
        mapping keyed by an explicit stable service identity; callers must
        name that identity rather than selecting a credential by address.
        """
        services = self.config.get('services') or {}
        if services and not isinstance(services, dict):
            raise HubError('identity_rejected', 'service registry must be keyed by identity')
        service_id = req.get('service_id')
        if service_id is not None:
            if not isinstance(service_id, str) or not service_id or service_id not in services:
                raise HubError('identity_rejected', 'unknown service identity')
            cfg = services[service_id]
            if not isinstance(cfg, dict):
                raise HubError('identity_rejected', 'invalid service binding')
            return service_id, cfg
        # Keep the existing OpenClaw configuration path working unchanged.
        cfg = self.config.get('service') or {}
        if cfg:
            return 'openclaw', cfg
        raise HubError('identity_rejected', 'service identity required')

    def _validate_service_registry(self):
        """Reject ambiguous service ownership before touching endpoint state."""
        services = self.config.get('services') or {}
        if services and not isinstance(services, dict):
            raise HubError('identity_rejected', 'service registry must be keyed by identity')
        bindings = []
        legacy = self.config.get('service') or {}
        if legacy:
            bindings.append(('openclaw', legacy))
        bindings.extend(services.items())
        seen = {}
        for service_id, cfg in bindings:
            if not isinstance(cfg, dict):
                raise HubError('identity_rejected', 'invalid service binding')
            for field in ('participant_id', 'address'):
                value = cfg.get(field)
                if value and (field, value) in seen:
                    raise HubError('identity_rejected', f'duplicate service {field}')
                if value:
                    seen[(field, value)] = service_id

    def service(self, pid, uid, req, query_only=False):
        query_only = query_only or getattr(self, '_query_only_service', False)
        self._validate_service_registry()
        service_id, cfg = self._service_binding(req)
        if type(cfg.get('read_only', False)) is not bool:
            raise HubError('configuration_error', 'invalid service read-only policy')
        if not all(cfg.get(key) for key in ('token', 'address', 'participant_id')):
            raise HubError('identity_rejected', 'incomplete service binding')
        if uid != os.getuid() or not cfg.get('token') or not secrets.compare_digest(str(req.get('service_token', '')), cfg['token']):
            raise HubError('identity_rejected', 'invalid service credential')
        if req.get('address', cfg['address']) != cfg['address']:
            raise HubError('identity_rejected', 'service address mismatch')
        platform = cfg.get('platform', 'openclaw' if service_id == 'openclaw' else service_id)
        if service_id != 'openclaw' and platform == 'openclaw':
            raise HubError('identity_rejected', 'non-OpenClaw service cannot use openclaw platform')
        label = cfg.get('launchd_label')
        if not label:
            raise HubError('identity_rejected', 'service launchd binding required')
        listing = subprocess.run(['/bin/launchctl', 'list', label], capture_output=True, text=True, timeout=2)
        match = re.search(r'"PID"\s*=\s*(\d+)', listing.stdout)
        if listing.returncode or not match or int(match.group(1)) != pid:
            raise HubError('identity_rejected', 'caller is not the registered main service process')
        # Credentials are scoped to this participant only. Bind incarnation to
        # kernel peer process start, never to caller-supplied identity fields.
        from identity import _process_info
        info = _process_info(pid)
        start = info['pid_start']
        legacy_binding = req.get('service_id') is None and bool(self.config.get('service'))
        endpoint_seed = (f"{self.config['host_id']}:{cfg['participant_id']}:{pid}:{start}"
                         if legacy_binding else
                         f"{self.config['host_id']}:{service_id}:{cfg['participant_id']}:{pid}:{start}")
        ep = dict(endpoint_id=str(uuid.uuid5(uuid.NAMESPACE_URL, endpoint_seed)),
                  participant_id=cfg['participant_id'], host_id=self.config['host_id'],
                  session=cfg['address'], pane='', pid=pid, pid_start=start,
                  runtime_id=f'{pid}:{start}', platform=platform, address=cfg['address'],
                  service_id=service_id, directory_profile=cfg.get('directory_profile', {}))
        # A generation-bound service is a principal, not a process/conversation
        # persona. Authenticate the current launchd process above on every call,
        # then retain its mailbox across process restarts within one enrollment.
        # Rotating the operator-owned generation revokes this continuity.
        generation = cfg.get('binding_generation') if not legacy_binding else None
        if not legacy_binding and 'binding_generation' in cfg and (
                not isinstance(generation, str) or not generation or len(generation) > 256):
            raise HubError('configuration_error', 'invalid service enrollment generation')
        if generation and req.get('binding_generation') != generation:
            raise HubError('stale_session', 'service enrollment generation revoked')
        if query_only and generation and req.get('binding_generation') != generation:
            raise HubError('identity_rejected', 'current service enrollment evidence required')
        if generation:
            ep.update(endpoint_id=str(uuid.uuid5(uuid.NAMESPACE_URL,
                      f"{self.config['host_id']}:{service_id}:{cfg['participant_id']}:{generation}")),
                      pid=0, pid_start=0, runtime_id=f'{service_id}:{generation}')
        identity = self.hub('diagnostic_identity', active_only=True) if query_only else None
        previous = identity['endpoints'] if identity is not None else self.hub('endpoints_list', active_only=True)['endpoints']
        if query_only:
            matches = [old for old in previous if old['endpoint_id'] == ep['endpoint_id']
                       and not old['retired'] and old['participant_id'] == ep['participant_id']]
            if len(matches) != 1:
                raise HubError('identity_rejected', 'registered service diagnostic evidence unavailable')
            ep['incarnation'] = matches[0].get('incarnation')
            return ep
        for old in previous:
            if old['participant_id'] == ep['participant_id'] and old['endpoint_id'] != ep['endpoint_id'] and not old['retired']:
                self.hub('endpoint_retire', endpoint_id=old['endpoint_id'])
        self.hub('endpoint_register', **ep)
        for row in self.hub('endpoints_list', active_only=True)['endpoints']:
            if row.get('endpoint_id') == ep['endpoint_id']:
                ep['incarnation'] = row.get('incarnation')
                break
        return ep

    def service_scope_required(self, req):
        service_id, cfg = self._service_binding(req)
        required = cfg.get('scope_required', service_id != 'openclaw')
        if type(required) is not bool:
            raise HubError('configuration_error', 'invalid service scope requirement')
        return required

    def service_policy(self, req, target=None):
        service_id, cfg = self._service_binding(req)
        if not self.service_scope_required(req) and 'allowed_addresses' not in cfg:
            return None  # Preserve the independent legacy OpenClaw contract.
        if cfg.get('messaging_scope') == 'workspace':
            return None  # Enrolled development peers share ordinary MSG destinations.
        scope = policy_scope(cfg)
        if target is not None and target not in scope:
            raise HubError('scope_denied', 'target is outside authorized service policy')
        return scope

    def submit(self, ep, req, reply=False, *, trusted_origin=None):
        if any(key in ('origin', 'external_origin', 'provenance', 'host_attested', 'verified')
               or key.startswith('origin_') for key in req):
            raise HubError('invalid_message', 'caller-supplied origin is not supported')
        mid = req.get('submission_id')
        if not isinstance(mid, str) or not mid or len(mid) > 128:
            raise HubError('invalid_message', 'persisted submission_id required')
        envelope = dict(message_id=mid, sender_endpoint=ep['endpoint_id'], body=req.get('body', ''), kind='chat')
        if trusted_origin is not None:
            envelope['external_origin'] = trusted_origin
        if reply:
            original = self.hub('query_local' if req.get('defer_remote') is True else 'query', endpoint_id=ep['endpoint_id'], message_id=req['message_id'])
            if not original.get('reader_is_recipient', original['recipient_endpoint'] == ep['endpoint_id']):
                raise HubError('identity_rejected', 'not original recipient')
            envelope.update(in_reply_to=original['message_id'], thread_id=original['thread_id'])
        else:
            envelope['target'] = req.get('target')
        from submission_queue import duplicate_work_receipt
        fenced = duplicate_work_receipt(self, ep, envelope)
        if fenced is not None: return fenced
        if req.get('defer_remote') is True:
            from submission_queue import enqueue
            return enqueue(self, ep, req, envelope,
                target_address=original['sender_address'] if reply else req.get('target'))
        serialized = json.dumps(envelope, sort_keys=True, ensure_ascii=False)
        try:
            # Serialize legacy journal insertion against deferred enqueue. A
            # duplicate check before this lock alone would have a TOCTOU gap.
            self.db.execute('BEGIN IMMEDIATE')
            fenced = duplicate_work_receipt(self, ep, envelope)
            if fenced is not None:
                self.db.commit()
                return fenced
            old = self.db.execute('SELECT * FROM submissions WHERE message_id=?', (mid,)).fetchone()
            prior_actor = False
            if old:
                prior_actor = old['endpoint_id'] != ep['endpoint_id']
                saved = dict(envelope, sender_endpoint=old['endpoint_id']) if prior_actor else envelope
                if (old['envelope'] != json.dumps(saved, sort_keys=True, ensure_ascii=False)
                        or (prior_actor and (ep.get('platform') != 'cdx' or ep.get('service_id') or trusted_origin))):
                    raise HubError('id_conflict', 'submission ID has different payload or sender')
                envelope = saved
            self.db.execute('INSERT OR IGNORE INTO submissions VALUES(?,?,?)', (mid, ep['endpoint_id'], serialized))
            self.db.commit()
        except HubError:
            self.db.rollback()
            raise
        except (OSError, sqlite3.Error) as exc:
            self.db.rollback()
            classified = resource_error(exc, 'local_persistence')
            raise classified or HubError('unavailable', 'host journal unavailable') from None
        try:
            if prior_actor:
                status = self.hub('submission_status', endpoint_id=ep['endpoint_id'], message=envelope)
                if status.get('found'):
                    return dict(status['receipt'], duplicate=True)
                raise HubError('reconciliation_required', 'original sender changed and Hub acceptance is unconfirmed')
            fields = {}
            if not reply and ep.get('service_id'):
                fields['service_scope_required'] = self.service_scope_required(req)
                scope = self.service_policy(req)
                if scope is not None: fields['authorized_targets'] = scope
                elif self._service_binding(req)[1].get('messaging_scope') == 'workspace':
                    fields['messaging_scope'] = 'workspace'
            return self.hub('submit', message=envelope, **fields)
        except (OSError, sqlite3.Error) as exc:
            raise resource_error(exc, 'authority_rpc') or HubError('unavailable', 'authority RPC unavailable') from None

    def delivery_status(self, endpoint_id, message_id, reason, *, native_observation=None):
        """Record a nonterminal delivery diagnostic without changing state."""
        try:
            return self.hub('delivery_status', endpoint_id=endpoint_id, message_id=message_id, reason=reason,
                            native_observation=native_observation)
        except HubError:
            return None

    def _event_service(self, recipient_endpoint):
        endpoints = self.hub('endpoints_list', active_only=True)['endpoints']
        recipient = next((ep for ep in endpoints if ep['endpoint_id'] == recipient_endpoint
                          and not ep.get('retired') and ep.get('host_id') == self.config['host_id']), None)
        services = self.config.get('services') or {}
        matches = [cfg for cfg in services.values() if isinstance(cfg, dict)
                   and recipient and cfg.get('participant_id') == recipient['participant_id']
                   and cfg.get('event_bridge_socket')]
        return matches[0] if len(matches) == 1 else {}

    def _retry_event(self, caller, message_id):
        """Retry one live Dots event through the enrolled local bridge only."""
        message = self.hub('query', endpoint_id=caller['endpoint_id'], message_id=message_id)
        cfg = self._event_service(message.get('recipient_endpoint'))
        if not cfg:
            raise HubError('unavailable', 'Dots event bridge unavailable')
        endpoints = self.hub('endpoints_list', active_only=True)['endpoints']
        directory = self.hub('directory_list')['participants']
        if not any(p.get('participant_id') == cfg.get('participant_id')
                   and p.get('address') == cfg.get('address')
                   and p.get('host_id') == self.config['host_id'] for p in directory):
            raise HubError('identity_rejected', 'Dots participant is not locally configured')
        matches = [ep for ep in endpoints
                   if not ep.get('retired') and ep.get('host_id') == self.config['host_id']
                   and ep.get('participant_id') == cfg.get('participant_id')]
        if len(matches) != 1:
            raise HubError('identity_rejected', 'Dots endpoint is not uniquely enrolled')
        if message.get('recipient_endpoint') != matches[0].get('endpoint_id'):
            raise HubError('identity_rejected', 'message is not addressed to current Dots')
        if message.get('state') not in ('accepted', 'queued', 'adapter_received'):
            raise HubError('ineligible', 'message is not eligible for event retry')
        request = {'op': 'retry_event', 'message_id': message_id,
                   'actor_endpoint': caller['endpoint_id'],
                   'service_token': cfg.get('token')}
        try:
            result = rpc(cfg['event_bridge_socket'], request)
        except OSError:
            raise HubError('unknown', 'Dots event retry outcome unknown')
        except ValueError:
            raise HubError('unavailable', 'Dots event retry unavailable')
        except HubError as exc:
            if exc.code == 'unavailable':
                raise HubError('unknown', 'Dots event retry outcome unknown')
            raise HubError(exc.code, 'Dots event retry rejected')
        if not isinstance(result, dict):
            raise HubError('unavailable', 'Dots event retry unavailable')
        allowed = {'message_id', 'event_id', 'status', 'attempts', 'total_attempts', 'status_code', 'error_class'}
        return {key: result[key] for key in allowed if key in result}

    REPO_FIELDS = ('repo_id', 'path', 'depth', 'start', 'end', 'max_bytes', 'pattern', 'mode', 'case_sensitive',
                   'glob_include', 'glob_exclude', 'context', 'limit', 'cursor', 'snapshot_id', 'patch_id', 'changes', 'dry_run')

    def _repo_local(self):
        from repo_access import RepoAccess
        from repo_access_policy import RepoPolicy
        if getattr(self, '_repo_svc', None) is None:
            self._repo_svc = RepoAccess(RepoPolicy(), lambda: [
                p for p in self.hub('directory_list')['projects'] if p.get('host_id') == self.config['host_id']])
        return self._repo_svc

    def _repo(self, ep, op, req):
        """Read-only repo ops for an authenticated reader (pane or service).

        Who the reader is comes only from the authenticated endpoint. Whether it may
        read is the owning host's grant ledger (`repo_access_policy`); this method only
        routes: local projects are read here, others are forwarded to their owner.
        """
        from repo_access import RepoError
        reader = {'participant_id': ep['participant_id'], 'address': ep.get('address'), 'generation': ''}
        payload = {key: req[key] for key in self.REPO_FIELDS if key in req}
        try:
            if op == 'list':
                result = self._repo_local().list_repos(reader)
                if self.config.get('federated'):
                    remote = self.hub('repo_peer', endpoint_id=ep['endpoint_id'], repo_op='list')
                    result['repos'] = result['repos'] + remote.get('repos', [])
                    result['hosts_unavailable'] = remote.get('unavailable', [])
                return result
            target = payload.get('repo_id')
            owner = None
            if self.config.get('federated') and isinstance(target, str):
                projects = self.hub('directory_all')['projects']
                owners = {p['host_id'] for p in projects if target in (p.get('project_id'), p.get('alias'))}
                if len(owners) > 1:
                    raise RepoError('invalid_request')
                owner = next(iter(owners), None)
            if owner is None or owner == self.config['host_id']:
                return self._repo_local().handle(op, reader, payload)
            return self.hub('repo_peer', endpoint_id=ep['endpoint_id'], repo_op=op, host=owner, req=payload)
        except RepoError as exc:
            raise HubError(exc.code, str(exc)) from None

    def _pending(self, ep):
        """What this participant has sent that has not been presented yet.

        Grouped by recipient so a stuck conversation stands out. Where the recipient
        lives decides how far this host's copy can be trusted: only a recipient on this
        Mac reports truthfully here; for another Mac or a service the owning side holds
        the real state, which `message <ID>` fetches.
        """
        out = self.hub('outbox', endpoint_id=ep['endpoint_id'])
        now = out.get('now') or time.time()
        local_host = self.config.get('host_id')
        groups = {}
        checked = 0
        deadline = time.monotonic() + 12
        for item in out.get('messages', []):
            kind = item.get('recipient_kind')
            if kind not in ('cc', 'cdx'):
                where = 'service'
            elif item.get('recipient_host_id') == local_host:
                where = 'this_mac'
            else:
                where = 'other_mac'
            item['verified'] = where == 'this_mac'
            if where != 'this_mac' and checked < 25 and time.monotonic() < deadline:
                # The owning side holds the real state; this hub only has the hand-off
                # record. Ask it (bounded: at most 25 messages and 12 s per call).
                try:
                    fresh = self.hub('query', endpoint_id=ep['endpoint_id'], message_id=item['message_id'])
                    checked += 1
                    if isinstance(fresh, dict) and fresh.get('remote_state') != 'unavailable' and fresh.get('state'):
                        item['state'] = fresh['state']; item['verified'] = True
                except HubError:
                    pass
            if item['state'] not in ('accepted', 'queued', 'adapter_received', 'dispatching', 'uncertain'):
                continue  # presented or terminal on the owning side: nothing is stuck
            key = (item['target_address'], where)
            group = groups.setdefault(key, {'target': key[0], 'where': where, 'count': 0, 'states': {},
                                            'oldest_age_s': 0, 'oldest_message_id': None, 'newest_message_id': None})
            age = max(0, int(now - item['created_at']))
            group['count'] += 1
            if not item['verified']: group['unchecked'] = group.get('unchecked', 0) + 1
            group['states'][item['state']] = group['states'].get(item['state'], 0) + 1
            if age >= group['oldest_age_s']:
                group['oldest_age_s'] = age
                group['oldest_message_id'] = group['oldest_message_id'] or item['message_id']
            group['newest_message_id'] = item['message_id']
        ordered = sorted(groups.values(), key=lambda g: -g['oldest_age_s'])
        return {'groups': ordered, 'total': sum(g['count'] for g in ordered)}

    def dispatch(self, req, pid, uid):
        op = req.get('op')
        if uid != os.getuid():
            raise HubError('identity_rejected', 'local UID mismatch')
        if op == 'pane_health':
            if set(req) != {'op'}:
                raise HubError('identity_rejected', 'operator health takes no selectors or credentials')
            return self.hub('pane_health')
        if op == 'diagnostic_identity':
            result = self.hub('diagnostic_identity', **{key: req[key] for key in ('active_only', 'endpoint_ids') if key in req})
            if req.get('native_storage') is True:
                from identity import native_storage_status
                result['native_storage'] = native_storage_status()
            return result
        # Legacy service consumers must not take the public operator branch.
        if op in ('list', 'status', 'send_targets') and ('service_id' in req or 'service_token' in req):
            op = 'service_list' if op == 'send_targets' else 'service_' + op
            req = dict(req, op=op)
        if op == 'runtime_capabilities':
            # UID authentication suffices for this operator-only read, not tasks.
            from task_host import runtime_capabilities
            return {'host_capabilities': runtime_capabilities(),
                    'task_master': self.hub('task_capabilities')}
        if op == 'messaging_capabilities':
            own = ['send_targets_v1', 'service_policy_v1', 'read_only_diagnose', 'diagnostic_identity', 'query_only_service',
                   'resource_exhausted', 'recipient_recovery_v1', 'native_cc_v1', 'service_alias_scope_v1',
                   'service_generation_v1', 'conversation_mailbox_v1', 'submission_resume_v1',
                   'native_queue_scope_v1']
            hub_caps = self.hub('messaging_capabilities')
            from native_consumer import BACKEND_VERSION
            return {'host_capabilities': own, 'messaging_owner': hub_caps,
                    'native_runtime': {'host_version': HOST_BACKEND_VERSION,
                                       'consumer_version': BACKEND_VERSION,
                                       'context_response_limit': NATIVE_CONTEXT_LIMIT},
                    'native_consumer': {'backend_version': BACKEND_VERSION,
                                        'enabled': self.config.get('native_consumer_enabled') is True,
                                        'cc_enabled': self.config.get('native_cc_enabled') is True}}
        if op == 'status' and req.get('target'):
            target = req['target']
            participant_id = None
            if target in ('cc', 'cdx'):
                sender = self.caller(pid, uid, req)
                participant_id = sender['project_id'] + ':' + target
            directory = self.hub('directory_all' if self.config.get('federated') else 'directory_list')
            matches = [p for p in directory['participants']
                       if (p['participant_id'] == participant_id if participant_id else p['address'] == target)]
            if len(matches) != 1:
                raise HubError('unknown_target', 'unknown or ambiguous target')
            return matches[0]
        if op in ('list', 'status', 'directory'):
            # Read-only catalog for operator/GUI; no caller can mutate identity.
            return self.hub('directory_all' if self.config.get('federated') else 'directory_list')
        if op == 'directory-sync':
            return self.hub('directory_update', projects=req['projects'], expected_revision=req['expected_revision'])
        if op in ('recipient_list', 'recipient_resume', 'recipient_select', 'recipient_clear',
                  'recovery_grant', 'recovery_revoke'):
            if any(k in req for k in ('service_id', 'service_token')):
                raise HubError('unauthorized', 'service credentials cannot manage recipient selection')
            if req.get('conversation') or req.get('session') or req.get('as'):
                return self.recipient_operation(self.caller(pid, uid, req), req)
            # Explicit owner-local operator management, authenticated by the
            # existing Unix peer UID boundary. Never falls back after a failed
            # native claim and cannot consume historical bodies.
            from identity import _process_info
            observed = _process_info(pid)
            if observed.get('uid') != uid or type(observed.get('pid_start')) is not int:
                raise HubError('identity_rejected', 'operator process observation unavailable')
            return self.recipient_operation({'operator': dict(uid=uid, pid=pid,
                         pid_start=observed['pid_start'])}, req)
        is_service = isinstance(op, str) and op.startswith('service_')
        query_only_service = op == 'service_diagnose'
        self._query_only_service = query_only_service
        ep = self.service(pid, uid, req) if is_service else (
            self.caller_read_only(pid, uid, req) if op in ('diagnose', 'send_targets') else self.caller(pid, uid, req))
        if is_service:
            _, service_cfg = self._service_binding(req)
            read_only = service_cfg.get('read_only', False)
            if read_only and op not in ('service_whoami', 'service_list', 'service_status',
                    'service_inbox', 'service_message', 'service_diagnose',
                    'service_repo_list', 'service_repo_tree', 'service_repo_read', 'service_repo_search'):
                raise HubError('scope_denied', 'service is enrolled read-only')
        if op == 'service_telegram_ingress':
            from telegram_ingress import TelegramIngressAuthority, TelegramIngressError, select_binding
            service_id, cfg = self._service_binding(req)
            if service_id != 'telegram':
                raise HubError('identity_rejected', 'dedicated Telegram service required')
            settings = cfg.get('telegram_ingress')
            try:
                if not isinstance(settings, dict):
                    raise ValueError()
                if settings.get('mode') != 'long_poll' or not cfg.get('binding_generation'):
                    raise ValueError()
                raw = req.get('raw_update')
                if not isinstance(raw, str):
                    raise ValueError()
                binding = select_binding(settings, raw.encode('utf-8'))
                authority = TelegramIngressAuthority(binding)
                intent = authority.admit_authenticated_poll(raw.encode('utf-8'),
                    verified_bot_id=req.get('verified_bot_id'), now=time.time())
            except (ValueError, TypeError, KeyError, UnicodeError):
                raise HubError('identity_rejected', 'Telegram ingress validation failed') from None
            self.service_policy(req, intent.target)
            return self.submit(ep, {'service_id': service_id,
                                   'submission_id': intent.message_id,
                                   'target': intent.target, 'body': intent.body},
                               trusted_origin=intent.envelope()['external_origin'])
        if isinstance(op, str) and op.startswith('task_'):
            from task_host import dispatch
            return dispatch(self, ep, req)
        if op in ('recipient_list', 'recipient_select', 'recipient_clear',
                  'recovery_grant', 'recovery_read', 'recovery_revoke', 'recovery_reply'):
            if is_service:
                raise HubError('unauthorized', 'native caller required for recipient management')
            return self.recipient_operation(ep, req)
        if op == 'service_whoami':
            result = {key: ep.get(key) for key in ('endpoint_id', 'participant_id', 'host_id', 'address',
                                                  'session', 'runtime_id', 'platform', 'incarnation')}
            service_id, cfg = self._service_binding(req)
            result.update(service_id=service_id, binding_generation=cfg.get('binding_generation'))
            try:
                scope = self.service_policy(req)
                workspace = cfg.get('messaging_scope') == 'workspace'
                public_scope = [] if workspace else scope
                result.update(allowed_addresses=public_scope, policy_state='valid',
                              messaging_scope='workspace' if workspace else 'restricted',
                              policy_revision=policy_revision(public_scope) if public_scope is not None else None)
            except HubError as exc:
                if exc.code != 'configuration_error':
                    raise
                result.update(allowed_addresses=[], policy_state='invalid', policy_revision=None)
            return result
        if op in ('service_reconcile', 'service_cancel_submission'):
            from submission_queue import control
            return control(self, ep, req, 'reconcile' if op == 'service_reconcile' else 'cancel')
        if op == 'service_diagnose':
            if not isinstance(req.get('submission_id'), str) or not req['submission_id']:
                raise HubError('invalid_message', 'submission ID required')
            from submission_queue import local_view, legacy_diagnostic
            pending = local_view(self, ep, req['submission_id'], diagnostic=True)
            if pending is not None:
                if pending['hub_acceptance'] != 'committed':
                    return pending
                evidence = self.hub('diagnose_local', endpoint_id=ep['endpoint_id'],
                                    message_id=req['submission_id'])
                return {**pending, **evidence}
            legacy = legacy_diagnostic(self, ep, req['submission_id'])
            if legacy is not None: return legacy
            return self.hub('diagnose_local', endpoint_id=ep['endpoint_id'], message_id=req['submission_id'])
        if op in ('service_list', 'service_status'):
            if op == 'service_status' and (not isinstance(req.get('target'), str) or not req['target']):
                raise HubError('invalid_request', 'target required')
            scope = self.service_policy(req, req.get('target') if op == 'service_status' else None)
            fields = dict(endpoint_id=ep['endpoint_id'], authorized_targets=scope)
            if op == 'service_status': fields['addresses'] = [req['target']]
            directory = self.hub('send_targets', **fields)
            participants = [p for p in directory['participants']
                            if scope is None or p['address'] in scope]
            if op == 'service_list':
                return dict(directory, participants=[p for p in participants if p['available']]
                            if scope is None else participants, projects=[])
            matches = [p for p in participants if p['address'] == req.get('target')]
            if len(matches) != 1:
                raise HubError('unknown_target', 'unknown or ambiguous target')
            return matches[0]
        if op == 'send_targets':
            return self.hub('send_targets', endpoint_id=ep['endpoint_id'])
        if op == 'service_begin_present':
            if not isinstance(req.get('message_id'), str) or not req['message_id']:
                raise HubError('invalid_message', 'message ID required')
            return self.hub('begin_present', endpoint_id=ep['endpoint_id'], message_id=req['message_id'])
        repo_base = op[8:] if is_service else op
        if repo_base in ('repo_list', 'repo_tree', 'repo_read', 'repo_search', 'repo_write', 'repo_revert'):
            return self._repo(ep, repo_base[5:], req)
        if op == 'pending':
            return self._pending(ep)
        if op == 'reconcile':
            from submission_queue import legacy_diagnostic
            mid = req.get('message_id')
            if not isinstance(mid, str) or not 1 <= len(mid) <= 128:
                raise HubError('invalid_message', 'submission ID required')
            outcome = legacy_diagnostic(self, ep, mid, native_continuity=True)
            if outcome is None:
                raise HubError('not_found', 'owned submission journal not found')
            return outcome
        if op == 'whoami':
            return {key: ep.get(key) for key in ('endpoint_id', 'participant_id', 'project_id', 'host_id',
                                                  'address', 'session', 'runtime_id', 'platform', 'thread_id', 'session_id')}
        if op == 'doctor':
            return {'ok': True, 'endpoint': ep, 'conversation': req.get('conversation') or {},
                    'selectors': {'session': req.get('session'), 'as': req.get('as')}}
        if op == 'diagnose':
            if not isinstance(req.get('message_id'),str) or not req['message_id']:
                raise HubError('invalid_message','message ID required')
            operator = ep.get('project_id') in self.config.get('diagnostic_projects',[])
            result = self.hub('diagnose', endpoint_id=ep['endpoint_id'],
                              message_id=req['message_id'], operator_diagnostic=operator)
            result['notification'] = {'status': 'unknown', 'reason': 'not_local_or_not_supported'}
            cfg = (self._event_service(result.get('recipient_endpoint'))
                   if ep['endpoint_id'] in (result.get('sender_endpoint'), result.get('recipient_endpoint'))
                   and result.get('recipient_host_id') == self.config['host_id'] else {})
            # Bridge state belongs to its owner Host. Operator diagnosis must
            # not expand access to service notification state beyond parties.
            if (cfg.get('event_bridge_socket')
                    and result.get('recipient_host_id') == self.config['host_id']
                    and ep['endpoint_id'] in (result.get('sender_endpoint'), result.get('recipient_endpoint'))
                    and cfg.get('event_bridge_socket')):
                endpoints = self.hub('endpoints_list', active_only=True)['endpoints']
                if any(e['endpoint_id'] == result.get('recipient_endpoint')
                       and e['participant_id'] == cfg.get('participant_id') for e in endpoints):
                    try:
                        detail = rpc(cfg['event_bridge_socket'], {
                            'op': 'event_diagnostic', 'message_id': req['message_id'],
                            'service_token': cfg.get('token')}, timeout=2)
                        result['notification'] = {'status': 'available', **detail}
                    except (OSError, ValueError, HubError):
                        result['notification'] = {'status': 'unknown', 'reason': 'bridge_unavailable'}
            result['presentation_wait_prolonged'] = (
                result.get('state') in ('accepted', 'queued', 'adapter_received', 'dispatching', 'uncertain')
                and not result.get('presentation_confirmed')
                and time.time() - result['created_at'] >= 300)
            return result
        if op == 'cancel':
            if not isinstance(req.get('message_id'), str) or not req['message_id']:
                raise HubError('invalid_message', 'message ID required')
            return self.hub('cancel', endpoint_id=ep['endpoint_id'], message_id=req['message_id'])
        if op == 'retry_event':
            if not isinstance(req.get('message_id'), str) or not req['message_id']:
                raise HubError('invalid_message', 'message ID required')
            return self._retry_event(ep, req['message_id'])
        if op in ('send', 'reply', 'service_send', 'service_reply'):
            if op == 'service_send':
                self.service_policy(req, req.get('target'))
            return self.submit(ep, req, reply=op.endswith('reply'))
        if op == 'service_claim':
            return self.hub('claim', endpoint_id=ep['endpoint_id'], limit=min(int(req.get('limit', 8)), 32))
        if op == 'service_receipt':
            return self.hub('receipt', endpoint_id=ep['endpoint_id'], message_id=req['message_id'],
                            state=req['state'], evidence=json.dumps(req.get('evidence', {})))
        if op in ('inbox', 'service_inbox'):
            return self.hub('inbox', endpoint_id=ep['endpoint_id'],
                            cursor=req.get('cursor', 0), limit=req.get('limit', 100),
                            pending_only=req.get('pending_only', False))
        if op == 'inbox_notice':
            # Metadata-only safe-point read. It never claims or presents rows;
            # the helper owns local notice deduplication.
            return self.hub('inbox_notice', endpoint_id=ep['endpoint_id'],
                            cursor=req.get('cursor', 0), limit=3)
        if op in ('message', 'service_message'):
            if op == 'service_message':
                from submission_queue import local_view
                pending = local_view(self, ep, req['message_id'])
                if pending is not None: return pending
            return self.hub('query_local' if is_service else 'query', endpoint_id=ep['endpoint_id'], message_id=req['message_id'])
        if op == 'service_receive_work':
            return self.hub('receive_work', endpoint_id=ep['endpoint_id'],
                **{k: req[k] for k in ('message_id','action','claim_id','body') if k in req})
        if op == 'service_receive_finish':
            return self.hub('receive_finish', endpoint_id=ep['endpoint_id'], message_id=req['message_id'], claim_id=req.get('claim_id'))
        if op in ('ack', 'service_ack'):
            message = self.hub('query', endpoint_id=ep['endpoint_id'], message_id=req['message_id'])
            if not message.get('reader_is_recipient', message['recipient_endpoint'] == ep['endpoint_id']):
                raise HubError('identity_rejected', 'only recipient may acknowledge')
            result = self.hub('receipt', endpoint_id=ep['endpoint_id'], message_id=message['message_id'],
                              state='presented', explicit_ack=True,
                              evidence='bound recipient explicit acknowledgement after inbox consumption')
            self.db.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?,?,?,?,?)',
                            (message['message_id'], ep['endpoint_id'], json.dumps(message), 'presented', None, time.time()))
            self.db.execute("UPDATE deliveries SET state='presented' WHERE message_id=?", (message['message_id'],))
            self.db.commit()
            return result
        if op == 'native_cc_poll':
            from native_cc import poll
            return poll(self, ep)
        if op == 'native_resolve':
            from native_consumer import resolve
            return resolve(self, ep, req)
        if op == 'prompt_receipt':
            row = self.db.execute('SELECT * FROM deliveries WHERE message_id=?', (req.get('message_id'),)).fetchone()
            digest = hashlib.sha256(normalize_prompt(str(req.get('prompt', ''))).encode()).hexdigest()
            if not row or row['endpoint_id'] != ep['endpoint_id'] or row['prompt_hash'] != digest:
                raise HubError('identity_rejected', 'prompt does not match pinned delivery')
            observed_runtime = ep.get('observed_runtime_id') or ep['runtime_id']
            native_ids={observed_runtime}
            if ep.get('platform') == 'cdx':
                native_ids.update(ep.get(key) for key in ('thread_id','session_id') if ep.get(key))
            if req.get('runtime_id') not in native_ids:
                raise HubError('identity_rejected', 'prompt runtime mismatch')
            self.db.execute("UPDATE deliveries SET state='presented',updated=? WHERE message_id=?", (time.time(), row['message_id']))
            self.db.commit()
            return self.hub('receipt', endpoint_id=ep['endpoint_id'], message_id=row['message_id'], state='presented', evidence='bound UserPromptSubmit exact prompt hash')
        raise HubError('unknown_op', 'unsupported host operation')

    def _current_delivery_endpoint(self, endpoint_id):
        # Historical receipt recovery can outlast the heartbeat TTL. Refresh at
        # message boundaries, and never continue on an incarnation retired by it.
        if time.monotonic() - self.refreshed >= 10:
            self.refresh()
        return next((ep for ep in self.endpoints if ep['endpoint_id'] == endpoint_id), None)

    def _reopen_delivery_journal(self):
        """Discard a suspect connection; never recreate or recover delivery rows."""
        self.db.close()
        mode = 'ro' if self.read_only else 'rw'
        db = sqlite3.connect('file:' + quote(str(self.config['journal']), safe='/') + '?mode=' + mode, uri=True)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA synchronous=FULL')
            # Missing/schema-damaged journals fail closed, not a new blank ledger.
            for table in ('deliveries', 'submissions', 'delivery_diagnostics'):
                db.execute('SELECT message_id FROM ' + table + ' LIMIT 0')
        except Exception:
            db.close()
            raise
        self.db = db
        self._journal_needs_reopen = False

    def delivery_tick(self):
        if self._journal_needs_reopen:
            self._reopen_delivery_journal()
        # Collect all owned transport children, even if their endpoint vanished,
        # delivery was disabled, or this tick visits a different claim page.
        if self.native_publisher is not None:
            self.native_publisher.maintain(self)
        if time.monotonic() - self.refreshed >= 10:
            self.refresh()
        if not self.config.get('delivery_enabled', False):
            return
        for row in self.db.execute("SELECT * FROM deliveries WHERE state='reserving' AND updated<? "
                                   "ORDER BY updated LIMIT 4", (time.time() - 2,)).fetchall():
            self._recover_unwritten_terminal(row, 'endpoint_unavailable')
        for ep in list(self.endpoints):
            try:
                self._deliver_endpoint(ep)
            except (OSError, HubError, ValueError, subprocess.SubprocessError, sqlite3.Error) as exc:
                # Roll back only uncommitted local work. Durable reservation and
                # unknown-effect fences survive; other recipients still run.
                try: self.db.rollback()
                except sqlite3.Error:
                    self._journal_needs_reopen = True
                    self._reopen_delivery_journal()
                print('delivery endpoint failure: ' + type(exc).__name__, file=sys.stderr, flush=True)

    def _recover_unwritten_terminal(self, row, reason):
        envelope = json.loads(row['envelope'])
        held = envelope['_terminal_reservation']
        mid, ep = row['message_id'], row['endpoint_id']
        try:
            status = self.hub('defer_unwritten_terminal', endpoint_id=ep, message_id=mid,
                              incarnation=held['incarnation'], terminal_reservation=held['id'], reason=reason)
        except (HubError, OSError):
            try:
                status = self.hub('query', endpoint_id=ep, message_id=mid)
            except (HubError, OSError):
                status = {}
            # A pending snapshot cannot rule out a reserve RPC still in
            # flight. Only a successful release or a terminal read settles it.
            if isinstance(status, dict) and status.get('state') in ('accepted', 'queued', 'adapter_received'):
                status = {}
        current = status.get('state') if isinstance(status, dict) and status.get('message_id') == mid else None
        if current in ('adapter_received', 'cancelled', 'expired', 'rejected', 'stale_session', 'presented'):
            del envelope['_terminal_reservation']
            state = 'received' if current == 'adapter_received' else current
            self.db.execute("UPDATE deliveries SET envelope=?,state=?,updated=? WHERE message_id=? AND state='reserving'",
                            (json.dumps(envelope), state, time.time(), mid))
        else:
            self.db.execute("UPDATE deliveries SET updated=? WHERE message_id=? AND state='reserving'", (time.time(), mid))
        self.db.commit()

    def _deliver_endpoint(self, ep):
        """One recipient fault boundary on the existing shared scheduler."""
        ep = self._current_delivery_endpoint(ep['endpoint_id'])
        if ep is None:
            return
        from native_publication import selected as queue_selected
        queue_selected_for_endpoint = queue_selected(self, ep)
        if queue_selected_for_endpoint is None:
            return
        native_follow = queue_selected_for_endpoint and self.config.get('native_consumer_enabled') is True
        terminal_follow = (not queue_selected_for_endpoint if 'native_queue_scope' in self.config
                           else self.config.get('native_queue_enabled') is not True)
        page = self.hub('claim', endpoint_id=ep['endpoint_id'],
                        limit=32 if queue_selected_for_endpoint else 1,
                        native_follow=native_follow,
                        terminal_follow=terminal_follow,
                        after_sequence=self.claim_sequences.get(ep['endpoint_id'], 0))
        claims = page['messages']
        # SQL end wraps on the next tick (filtered empty need not). Restart resets only this scan
        # hint; durable local presentation/unknown ownership never resets.
        self.claim_sequences[ep['endpoint_id']] = page['next_sequence']
        claimed_ids = {m['message_id'] for m in claims}
        for pending in self.db.execute("SELECT envelope,message_id FROM deliveries WHERE endpoint_id=? AND state IN ('dispatching','uncertain')", (ep['endpoint_id'],)):
            if pending['message_id'] not in claimed_ids:
                claims.append(json.loads(pending['envelope']))
        # Native/Hub preflight may wait on another process or host. Complete
        # it before the first journal write, so unrelated callers can commit.
        actor_bindings = {}
        for msg in claims:
            if not msg.get('delivery_actor') or msg['delivery_actor'].get('route') == 'terminal':
                continue
            saved = self.db.execute('SELECT endpoint_id,state FROM deliveries WHERE message_id=?',
                                    (msg['message_id'],)).fetchone()
            if saved and saved['endpoint_id'] == ep['endpoint_id'] and saved['state'] != 'received':
                continue
            from native_consumer import _hook_binding
            native, _ = _hook_binding(self, ep)
            current = self.hub('query', endpoint_id=ep['endpoint_id'], message_id=msg['message_id'])
            actor_bindings[msg['message_id']] = (native, current)
        # Journal the bounded claim page before starting its first native
        # child, so a fast hook can coalesce the whole already-claimed set.
        for msg in claims:
            transferred = bool(msg.get('delivery_actor'))
            # Preserve the origin for new local rows too. Existing unknown/body
            # rows must never be reset by a successor's claim.
            origin = msg['recipient_endpoint'] if transferred else ep['endpoint_id']
            self.db.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?,?,?,?,?)',
                (msg['message_id'], origin, json.dumps(msg), 'received', None, time.time()))
            saved = self.db.execute('SELECT endpoint_id,state FROM deliveries WHERE message_id=?', (msg['message_id'],)).fetchone()
            if transferred and msg['delivery_actor'].get('route') == 'terminal':
                if saved['state'] == 'received':
                    from native_notice import content_digest
                    stored = self.db.execute('SELECT envelope FROM deliveries WHERE message_id=?',
                                             (msg['message_id'],)).fetchone()
                    envelope = json.loads(stored['envelope'])
                    actor = msg['delivery_actor']
                    if (actor['endpoint_id'] == ep['endpoint_id'] and actor['incarnation'] == ep['incarnation']
                            and '_native_route' not in envelope and content_digest(envelope) == actor['content_hash']):
                        self.db.execute("UPDATE deliveries SET endpoint_id=?,envelope=? WHERE message_id=? AND state='received'",
                                        (ep['endpoint_id'], json.dumps(msg), msg['message_id']))
                continue
            if transferred and (saved['endpoint_id'] != ep['endpoint_id'] or saved['state'] == 'received'):
                from native_notice import bind_actor
                binding = actor_bindings.get(msg['message_id'])
                if binding is None:
                    raise HubError('reconciliation_required', 'delivery actor changed during preflight')
                native, current = binding
                bind_actor(self.db, ep, native, current, reconcile_rejected=(saved['state'] == 'uncertain'))
        self.db.commit()
        for msg in claims:
            ep = self._current_delivery_endpoint(ep['endpoint_id'])
            if ep is None:
                break
            mid = msg['message_id']
            self.db.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?,?,?,?,?)',
                            (mid, ep['endpoint_id'], json.dumps(msg), 'received', None, time.time()))
            self.db.commit()
            row = self.db.execute('SELECT * FROM deliveries WHERE message_id=?', (mid,)).fetchone()
            if row['endpoint_id'] != ep['endpoint_id'] or row['state'] == 'reserving':
                continue
            from native_consumer import owns, recover
            native_owned = owns(self.db, mid)
            local_envelope = json.loads(row['envelope'])
            pinned_native = local_envelope.get('_native_route') in ('native-v1', 'native-cc-v1')
            from native_cc import selected as cc_selected
            terminal_actor = local_envelope.get('delivery_actor', {}).get('route') == 'terminal'
            native_selected = (not terminal_actor and row['state'] == 'received' and (pinned_native or
                               queue_selected_for_endpoint
                               or cc_selected(self, ep)))
            if native_selected and not pinned_native:
                # Persist route ownership before identity/prepare/I/O. Turning
                # the feature off later is never permission for terminal paste.
                local_envelope['_native_route'] = 'native-cc-v1' if ep.get('platform') == 'cc' else 'native-v1'
                changed = self.db.execute('UPDATE deliveries SET envelope=? WHERE message_id=? AND envelope=?',
                    (json.dumps(local_envelope), mid, row['envelope'])).rowcount
                self.db.commit()
                if changed != 1:
                    continue
            if native_selected:
                # Route selection precedes any terminal/composer operation.
                # Missing consumer/identity/transport cannot fall back to paste.
                if ep.get('platform') == 'cc':
                    try:
                        from native_cc import prepare_pending
                        prepare_pending(self, ep, mid)
                    except (HubError, OSError, ValueError):
                        self.delivery_status(ep['endpoint_id'], mid, 'adapter_error')
                elif self.config.get('native_consumer_enabled') is True:
                    from native_publication import Publisher
                    from native_queue import QueueError
                    if self.native_publisher is None:
                        self.native_publisher = Publisher()
                    try:
                        if not self.native_publisher.tick(self, ep, mid):
                            self.delivery_status(ep['endpoint_id'], mid, 'endpoint_unavailable')
                    except (HubError, QueueError, OSError, ValueError):
                        self.delivery_status(ep['endpoint_id'], mid, 'adapter_error')
                else:
                    self.delivery_status(ep['endpoint_id'], mid, 'adapter_error')
                native_owned = owns(self.db, mid)
            if native_owned or native_selected:
                # A native reference is not the original body. Never run the
                # terminal path or legacy user-prompt receipt for its row.
                if row['state'] in ('dispatching', 'uncertain'):
                    try: context_recorded = recover(self, ep, mid)
                    except (HubError, OSError, ValueError): context_recorded = False
                    if context_recorded:
                        # Do not close local reconciliation until Hub agrees.
                        # On a lost receipt response the next tick reads first,
                        # so an already-recorded receipt is never blindly sent.
                        current = self.hub('query', endpoint_id=ep['endpoint_id'], message_id=mid)
                        if current.get('state') != 'presented':
                            if current.get('state') not in ('dispatching', 'uncertain'):
                                continue
                            actor = current.get('delivery_actor')
                            binding = {}
                            if actor:
                                if actor.get('endpoint_id') != ep['endpoint_id'] or actor.get('incarnation') != ep['incarnation']:
                                    continue
                                binding = {k: actor[k] for k in ('incarnation', 'native_kind', 'native_id')}
                            current = self.hub('receipt', endpoint_id=ep['endpoint_id'], message_id=mid,
                                               state='presented', evidence='bound native reference plus same-turn exact peer additionalContext recorded; not model consumption or explicit ACK', **binding)
                        if current.get('message_id') == mid and current.get('state') == 'presented':
                            self.db.execute("UPDATE deliveries SET state='presented' WHERE message_id=?", (mid,))
                            self.db.commit()
                    elif row['state'] == 'dispatching' and time.time() - row['updated'] > 30:
                        self.mark_uncertain(mid, 'receipt_timeout')
                continue
            receipt_ep = ep
            if (row['state'] in ('dispatching', 'uncertain') and ep['platform'] == 'cdx'
                    and not (ep.get('thread_id') or ep.get('session_id'))):
                # Standalone tmux discovery intentionally has no native ID.
                # Read the hub's existing attestation for this exact immutable
                # endpoint, never infer a conversation from pane/project labels.
                try:
                    native_rows = self.hub('diagnostic_identity', active_only=True).get('endpoint_native', [])
                    markers = [n for n in native_rows if n.get('endpoint_id') == ep['endpoint_id']
                               and n.get('native_kind') in ('thread_id', 'session_id')]
                    if len(markers) == 1:
                        receipt_ep = dict(ep, thread_id=markers[0]['native_id'])
                except HubError:
                    pass  # older/unavailable hub leaves presentation unknown
            if (row['state'] in ('dispatching', 'uncertain') and ep['platform'] == 'cdx'
                    and codex_transcript_presented(receipt_ep, row['prompt_hash'])):
                self.hub('receipt', endpoint_id=ep['endpoint_id'], message_id=mid,
                         state='presented', evidence='bound Codex transcript exact prompt hash')
                self.db.execute("UPDATE deliveries SET state='presented' WHERE message_id=?", (mid,))
                self.db.commit()
                row = self.db.execute('SELECT * FROM deliveries WHERE message_id=?', (mid,)).fetchone()
            if row['state'] in ('dispatching', 'uncertain') and ep['platform'] == 'cc':
                observed_runtime = ep.get('observed_runtime_id') or ep['runtime_id']
                for transcript in (Path.home()/'.claude/projects').glob('*/'+observed_runtime+'.jsonl'):
                    try:
                        with transcript.open('rb') as handle:
                            handle.seek(max(0, transcript.stat().st_size - 262144))
                            tail = handle.read().decode(errors='replace')
                        for line in tail.splitlines():
                            try: event = json.loads(line)
                            except ValueError: continue
                            content = event.get('message', {}).get('content')
                            if event.get('type') == 'user' and isinstance(content, str):
                                digest = hashlib.sha256(normalize_prompt(content).encode()).hexdigest()
                                if digest == row['prompt_hash']:
                                    self.db.execute("UPDATE deliveries SET state='presented' WHERE message_id=?", (mid,)); self.db.commit()
                                    self.hub('receipt', endpoint_id=ep['endpoint_id'], message_id=mid, state='presented', evidence='bound Claude transcript exact prompt hash')
                                    break
                    except OSError: pass
                row = self.db.execute('SELECT * FROM deliveries WHERE message_id=?', (mid,)).fetchone()
            if row['state'] in ('uncertain', 'presented'):
                diagnostic=self.db.execute('SELECT reason FROM delivery_diagnostics WHERE message_id=?',(mid,)).fetchone()
                evidence=json.dumps({'delivery_reason':diagnostic['reason']}) if row['state']=='uncertain' and diagnostic else 'durable local journal'
                self.hub('receipt', endpoint_id=ep['endpoint_id'], message_id=mid, state=row['state'], evidence=evidence)
                continue
            if row['state'] == 'dispatching':
                self.delivery_status(ep['endpoint_id'], mid, 'waiting_input')
                if time.time() - row['updated'] > 30:
                    self.mark_uncertain(mid, 'receipt_timeout')
                continue
            # Native identity can exist without a tmux surface. Keep its
            # pending message intact; one unavailable pane must not kill
            # the shared delivery/heartbeat worker for all endpoints.
            if not isinstance(ep.get('pane'), str) or not ep['pane']:
                self.delivery_status(ep['endpoint_id'], mid, 'endpoint_unavailable')
                continue
            # Revalidate this exact process incarnation immediately before terminal access.
            from identity import _process_info
            try:
                current = _process_info(ep['pid'])
                if current['pid_start'] != ep['pid_start']:
                    self.delivery_status(ep['endpoint_id'], mid, 'endpoint_unavailable')
                    continue
            except (IdentityError, OSError):
                self.delivery_status(ep['endpoint_id'], mid, 'endpoint_unavailable')
                continue
            managed_tui = False
            expected = None
            if ep['platform'] == 'cdx':
                from tui_binding import relay_path
                managed_tui = bool(relay_path(current.get('command', '')))
            if terminal_actor or managed_tui:
                from identity import observe_tui_native
                if terminal_actor:
                    expected = local_envelope['delivery_actor']['native_id']
                else:
                    markers = self.hub('diagnostic_identity', endpoint_ids=[ep['endpoint_id']]).get('endpoint_native', [])
                    expected = markers[0]['native_id'] if len(markers) == 1 else None
                try:
                    observed = observe_tui_native(ep)
                except (IdentityError, OSError):
                    observed = {}
                if not expected or observed.get('thread_id') != expected:
                    self.delivery_status(ep['endpoint_id'], mid, 'endpoint_unavailable')
                    continue
            cache_kind = 'cc-cache' if ep['platform'] == 'cc' else 'codex-cache'
            observed_runtime = ep.get('observed_runtime_id') or ep['runtime_id']
            cache_path = Path.home()/'.local/state/tproj'/cache_kind/(hashlib.sha256(observed_runtime.encode()).hexdigest()+'.json')
            try:
                observed = json.loads(cache_path.read_text())
                if ep['platform'] == 'cc':
                    started = observed.get('last_user_prompt_at') if observed.get('turn_state') == 'running' else None
                else:
                    started = observed.get('observed_at') if observed.get('event') == 'prompt' else None
                # Statusline sampling can keep an abandoned running hint fresh
                # indefinitely. Only a recent prompt can bridge render lag.
                if (observed.get('pane_id') == ep['pane'] and type(started) in (int, float)
                        and -2 <= time.time() - started <= 5):
                    self.delivery_status(ep['endpoint_id'], mid, 'busy')
                    continue
            except (OSError, ValueError): pass
            guard_args = ['bash', str(Path(__file__).with_name('terminal-guard.sh')), ep['pane']]
            guard = subprocess.run(guard_args, capture_output=True, timeout=5)
            if guard.returncode:
                self.delivery_status(ep['endpoint_id'], mid, 'draft_protected')
                continue
            # The hub owns the atomic cancellation gate.  Claiming here
            # immediately before terminal access prevents a cancel racing
            # with paste from being reported as successful.
            token = str(uuid.uuid4())
            local_envelope['_terminal_reservation'] = {'id': token, 'incarnation': ep['incarnation']}
            self.db.execute("UPDATE deliveries SET state='reserving',envelope=?,updated=? WHERE message_id=?",
                            (json.dumps(local_envelope), time.time(), mid))
            self.db.commit()
            try:
                gate = self.hub('begin_present', endpoint_id=ep['endpoint_id'], message_id=mid,
                                terminal_recheck=True, terminal_reservation=token)
            except HubError:
                continue
            if not isinstance(gate, dict) or gate.get('ok') is False:
                continue
            def still_bound():
                process = _process_info(ep['pid'])
                return (process['pid_start'] == ep['pid_start']
                        and (expected is None or observe_tui_native(ep).get('thread_id') == expected))

            # Reservation can wait on another process while the user types
            # or changes threads. No terminal effect has happened yet.
            defer_reason = None
            try:
                if not still_bound():
                    defer_reason = 'endpoint_unavailable'
                elif subprocess.run(guard_args, capture_output=True, timeout=5).returncode:
                    defer_reason = 'draft_protected'
            except (IdentityError, OSError, subprocess.SubprocessError):
                defer_reason = 'endpoint_unavailable'
            if defer_reason:
                reserved = self.db.execute('SELECT * FROM deliveries WHERE message_id=?', (mid,)).fetchone()
                self._recover_unwritten_terminal(reserved, defer_reason)
                continue
            # Resolve displayed sender from the hub, never from a stale local alias copy.
            sender = msg.get('sender_address') or msg['sender_endpoint']
            if sender == 'gate':
                sender = 'OpenClaw Agent - Main'
            header = f"[from:{sender}] [tproj-message:{mid}] "
            body = f"{msg['body']}\n\nReply to this message with: tproj-msg reply {mid} --stdin"
            prompt = header + body
            self.db.execute("UPDATE deliveries SET state='dispatching',prompt_hash=?,updated=? WHERE message_id=?",
                            (hashlib.sha256(prompt.encode()).hexdigest(), time.time(), mid)); self.db.commit()
            try:
                buffer = 'tproj-msg-' + hashlib.sha256(mid.encode()).hexdigest()[:24]
                # Codex paste coalescing can replace immediately preceding
                # literal keystrokes. Keep its complete envelope in one paste.
                # Claude needs the sender outside its pasted_content wrapper.
                literal, pasted = paste_parts(ep['platform'], header, body)
                if literal:
                    subprocess.run(['tmux', 'send-keys', '-t', ep['pane'], '-l', '--', literal], check=True, timeout=5, capture_output=True)
                subprocess.run(['tmux', 'load-buffer', '-b', buffer, '-'], input=pasted.encode(), check=True, timeout=5, capture_output=True)
                subprocess.run(['tmux', 'paste-buffer', '-p', '-d', '-b', buffer, '-t', ep['pane']], check=True, timeout=5, capture_output=True)
                time.sleep(0.5)
                if not still_bound():
                    self.mark_uncertain(mid, 'dispatch_error')
                    continue
                subprocess.run(['tmux', 'send-keys', '-t', ep['pane'], 'Enter'], check=True, timeout=5, capture_output=True)
            except (IdentityError, subprocess.SubprocessError, OSError):
                self.mark_uncertain(mid, 'dispatch_error')


def main():
    parser = argparse.ArgumentParser(); parser.add_argument('--config', required=True)
    args = parser.parse_args()
    os.umask(0o077)
    config = load_config_snapshot(args.config, strict=True)
    path = Path(config['socket']); path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Lock prevents replacing a live adapter's socket during a mistaken launch.
    lock = open(str(path)+'.lock', 'a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    path.unlink(missing_ok=True)
    # Separate SQLite connections keep an unreachable remote catalog request
    # from blocking local sends or local terminal delivery.
    import threading
    recovery = Host(config)
    recovery.db.close()
    slots = threading.BoundedSemaphore(16)
    def handle(conn):
        host = None
        try:
            with conn:
                conn.settimeout(60)
                pid, uid = peer_credentials(conn)
                with conn.makefile('rwb') as stream:
                    raw = stream.readline(WIRE_LIMIT+1)
                    if len(raw) > WIRE_LIMIT or not raw.endswith(b'\n'):
                        raise HubError('invalid_request', 'request too large')
                    request = json.loads(raw)
                    read_only = False
                    try:
                        if not isinstance(request, dict):
                            raise HubError('invalid_request', 'request object required')
                        read_only = request.get('op') in ('diagnose', 'diagnostic_identity',
                                                          'service_diagnose', 'messaging_capabilities', 'send_targets', 'pane_health')
                        host = Host(load_config_snapshot(args.config, strict=True), recover=False, read_only=read_only)
                        result = success(host.dispatch(request, pid, uid))
                    except (HubError, IdentityError) as exc:
                        result = failure(exc if isinstance(exc, HubError) else HubError('identity_rejected', str(exc)))
                    except Exception as exc:
                        print("host dispatch failure: " + type(exc).__name__, file=sys.stderr, flush=True)
                        result = failure(resource_error(exc, 'outcome_query' if read_only else 'local_persistence')
                                         or HubError('unavailable', 'host operation failed'))
                    stream.write((json.dumps(result, ensure_ascii=False)+'\n').encode()); stream.flush()
        except (OSError, ValueError, HubError, IdentityError) as exc:
            print("host connection failure: " + type(exc).__name__, file=sys.stderr, flush=True)
        finally:
            if host: host.db.close()
            conn.close()
            slots.release()
    def delivery_loop():
        adapter = Host(config, recover=False)
        checker = Path.home() / 'bin/tproj-msg-check'
        previous, next_check, check = None, 0, None
        while True:
            try:
                adapter.delivery_tick()
                # Coalesce pane changes and recheck after the binding grace period.
                # No socket/SSH wait on the delivery thread or overlapping children.
                current = frozenset(ep['endpoint_id'] for ep in adapter.endpoints if ep.get('pane'))
                now = time.monotonic()
                if check is None or check.poll() is not None:
                    if (current != previous or now >= next_check) and checker.is_file():
                        check = subprocess.Popen([sys.executable, str(checker), '--operator', '--notify'],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        previous, next_check = current, now + 120
            except (OSError, HubError, ValueError, subprocess.SubprocessError, sqlite3.Error): pass
            time.sleep(1)
    def submission_loop():
        # Separate from caller threads and recipient delivery; reload grants on
        # every iteration. The work table contains only explicit new requests.
        from submission_queue import work_once
        while True:
            worker = None
            try:
                worker = Host(load_config_snapshot(args.config, strict=True), recover=False)
                work_once(worker, limit=1)
            except (OSError, HubError, ValueError, sqlite3.Error):
                print('deferred submission worker unavailable', file=sys.stderr, flush=True)
            finally:
                if worker: worker.db.close()
            time.sleep(1)
    threading.Thread(target=submission_loop,daemon=True).start()
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path)); os.chmod(path, 0o600); server.listen(16)
        threading.Thread(target=delivery_loop,daemon=True).start()
        while True:
            conn, _ = server.accept()
            if not slots.acquire(blocking=False):
                conn.close(); continue
            threading.Thread(target=handle,args=(conn,),daemon=True).start()

if __name__ == '__main__': main()
