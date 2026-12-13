"""Durable SQLite mailbox hub for the unified agent messaging contract."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import re
import os
import secrets
import socket
import sqlite3
import stat
import time
from urllib.parse import quote
import uuid
from pathlib import Path
from typing import Any

try:
    from .protocol import HubError, MAX_REQUEST, MAX_TTL, serve_socket, success, resource_error
    from .policy import check_policy
    from .native_notice import content_digest
    from . import recipient
except ImportError:  # allow the installed single-file entrypoint to be invoked directly
    from protocol import HubError, MAX_REQUEST, MAX_TTL, serve_socket, success, resource_error
    from policy import check_policy
    from native_notice import content_digest
    import recipient


HUB_NATIVE_VERSION = 3

WAIT_REASONS = ('waiting_input', 'busy', 'draft_protected', 'endpoint_unavailable', 'adapter_error', 'auth_required',
                'native_queue_accepted', 'native_queue_pending', 'native_publication_unknown', 'native_retry_pending',
                'native_subscriber_unavailable')
DIAGNOSTIC_REASONS = WAIT_REASONS + ('receipt_timeout', 'dispatch_error', 'adapter_interrupted')


def _receipt_reason(receipt):
    if not receipt: return None
    try: reason = json.loads(receipt['evidence']).get('delivery_reason')
    except (ValueError, TypeError, AttributeError): return None
    return reason if reason in DIAGNOSTIC_REASONS else None


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projects (project_id TEXT PRIMARY KEY, alias TEXT NOT NULL UNIQUE, host_id TEXT NOT NULL, path TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alias_history (alias TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS alias_redirect (alias TEXT PRIMARY KEY, successor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS participants (participant_id TEXT PRIMARY KEY, project_id TEXT, address TEXT NOT NULL UNIQUE, host_id TEXT NOT NULL, kind TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS endpoints (endpoint_id TEXT PRIMARY KEY, participant_id TEXT NOT NULL, host_id TEXT NOT NULL, session TEXT, pane TEXT, pid INTEGER, pid_start TEXT, runtime_id TEXT, platform TEXT, incarnation TEXT NOT NULL, last_heartbeat REAL NOT NULL, retired INTEGER NOT NULL DEFAULT 0, FOREIGN KEY(participant_id) REFERENCES participants(participant_id));
CREATE TABLE IF NOT EXISTS endpoint_native (endpoint_id TEXT PRIMARY KEY, native_kind TEXT NOT NULL, native_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, in_reply_to TEXT, sender_endpoint TEXT NOT NULL, target_address TEXT NOT NULL, recipient_endpoint TEXT, body TEXT NOT NULL, kind TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, payload_hash TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'accepted', adapter_received_at REAL, UNIQUE(message_id));
CREATE TABLE IF NOT EXISTS receipts (message_id TEXT PRIMARY KEY, state TEXT NOT NULL, evidence TEXT, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS native_delivery_owners (message_id TEXT PRIMARY KEY REFERENCES messages(message_id), original_recipient TEXT NOT NULL, actor_endpoint TEXT NOT NULL, actor_incarnation TEXT NOT NULL, content_hash TEXT NOT NULL, generation INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS message_recipient ON messages(recipient_endpoint, state, expires_at);
CREATE INDEX IF NOT EXISTS message_reply ON messages(in_reply_to, sender_endpoint);
""" + recipient.SCHEMA


class Hub:
    def __init__(self, db_path: str | os.PathLike, config: dict | str | os.PathLike | None = None,
                 read_only: bool = False):
        self.db_path = str(db_path)
        self.read_only = bool(read_only)
        self.config = self._load_config(config)
        self.host_tokens = self.config.get("hosts", {})
        self.admin_token = self.config.get("admin_token")
        try:
            if self.read_only:
                self.db = sqlite3.connect('file:' + quote(self.db_path, safe='/') + '?mode=ro', uri=True,
                                          isolation_level=None, check_same_thread=False)
            else:
                self.db = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        except (OSError, sqlite3.Error) as exc:
            classified = resource_error(exc, 'authority_persistence')
            if classified:
                raise classified from None
            raise HubError('unavailable', 'local messaging storage is unavailable') from None
        self.db.row_factory = sqlite3.Row
        if not self.read_only:
            try:
                self.db.executescript(SCHEMA)
                columns = {row[1] for row in self.db.execute('PRAGMA table_info(messages)')}
                if 'external_origin_json' not in columns:
                    try:
                        self.db.execute('ALTER TABLE messages ADD COLUMN external_origin_json TEXT')
                    except sqlite3.OperationalError:
                        # Concurrent request constructors may race this additive migration.
                        if 'external_origin_json' not in {r[1] for r in self.db.execute('PRAGMA table_info(messages)')}:
                            raise
                self.db.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES('directory_revision','0')")
                self.db.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES('maintenance','open')")
            except (OSError, sqlite3.Error) as exc:
                classified = resource_error(exc, 'authority_persistence')
                if classified:
                    raise classified from None
                raise HubError('unavailable', 'local messaging storage is unavailable') from None

    @staticmethod
    def _load_config(config):
        if config is None: return {}
        if isinstance(config, dict): return config
        with open(config, encoding="utf-8") as f: return json.load(f)

    def close(self): self.db.close()
    def _now(self): return time.time()
    def _row(self, q, args=()): return self.db.execute(q, args).fetchone()
    def _auth(self, req, admin=False):
        token = req.get("admin_token") if admin else req.get("host_token")
        ident = "admin" if admin else req.get("host_id")
        expected = self.admin_token if admin else self.host_tokens.get(ident)
        if not expected or not secrets.compare_digest(str(token or ""), str(expected)):
            raise HubError("unauthorized", "invalid credentials")
        return ident
    def _maintenance(self): return self._row("SELECT value FROM metadata WHERE key='maintenance'")[0]
    def _project(self, address):
        base, dot, role = address.rpartition(".")
        if not dot or role not in ("cc", "cdx"): raise HubError("unknown_target", "address must be project.cc or project.cdx")
        p = self._row("SELECT * FROM projects WHERE alias=?", (base,))
        if not p or self._row("SELECT 1 FROM alias_redirect WHERE alias=?", (base,)): raise HubError("unknown_target", "unknown project")
        return p, role
    def _redirect_target(self, target):
        """Map a retired project alias to the alias that replaced it (one hop), or None."""
        base, dot, role = target.rpartition(".")
        if not dot or role not in ("cc", "cdx"): return None
        r = self._row("SELECT successor FROM alias_redirect WHERE alias=?", (base,))
        return r[0] + "." + role if r else None
    def _submit_redirected(self, req):
        msg = req.get("message") or {}; target = msg.get("target")
        new = self._redirect_target(target) if isinstance(target, str) and target else None
        if not new: return self.submit(req)
        sender = self._row('SELECT participant_id FROM endpoints WHERE endpoint_id=?', (msg.get('sender_endpoint'),))
        self._redirect_scope(req, new, scope_required=self._service_scope_required(req, sender))
        # Rewrite before hashing so a retry of the same ID with the old name stays the same message.
        out = self.submit(dict(req, message=dict(msg, target=new)))
        return dict(out, renamed_from=target, renamed_to=new) if isinstance(out, dict) else out
    def _service_scope_required(self, req, sender):
        if 'service_scope_required' in req:
            required = req['service_scope_required']
            if type(required) is not bool:
                raise HubError('invalid_request', 'invalid Host scope requirement')
            return required
        # Old Hosts can still send native/project and legacy OpenClaw messages.
        # Other external senders need current Host policy evidence; do not infer
        # it from a product-specific endpoint platform name.
        party = self._row('SELECT project_id,kind FROM participants WHERE participant_id=?',
                          (sender['participant_id'],)) if sender else None
        return bool(party and party['project_id'] is None and party['kind'] != 'openclaw')

    @staticmethod
    def _redirect_scope(req, destination, *, scope_required=False):
        scope = req.get('authorized_targets')
        if scope_required and scope is None and req.get('messaging_scope') != 'workspace':
            raise HubError('unsupported', 'current Host service scope is required for alias redirect')
        if scope is not None and (not isinstance(scope, list)
                or any(not isinstance(x, str) for x in scope) or destination not in scope):
            raise HubError('scope_denied', 'renamed target is outside authorized service policy')

    def directory_retire(self, req):
        """Owner-side retirement of a local project alias that now lives elsewhere under `successor`."""
        self._auth(req, True); alias, successor = str(req.get("alias") or ""), str(req.get("successor") or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", successor) or successor == alias: raise HubError("invalid_request", "valid successor alias required")
        p = self._row("SELECT * FROM projects WHERE alias=?", (alias,))
        if not p or p["host_id"] != self.config.get("host_id"): raise HubError("unknown_target", "alias is not a local project")
        if self._row("SELECT 1 FROM alias_redirect WHERE alias=? OR alias=?", (alias, successor)): raise HubError("directory_conflict", "alias already retired or successor is retired")
        now = self._now()
        if self._row("SELECT 1 FROM endpoints e JOIN participants x ON x.participant_id=e.participant_id WHERE x.project_id=? AND e.retired=0 AND ?-e.last_heartbeat<=30", (p["project_id"], now)):
            raise HubError("project_in_use", "project has a live endpoint")
        self._tx()
        try:
            self.db.execute("INSERT OR IGNORE INTO alias_history(alias) VALUES(?)", (alias,))
            self.db.execute("INSERT INTO alias_redirect(alias,successor) VALUES(?,?)", (alias, successor))
            self.db.execute("UPDATE metadata SET value=CAST(value AS INTEGER)+1 WHERE key='directory_revision'")
            self._commit()
        except Exception: self._rollback(); raise
        return {"retired": alias, "successor": successor}
    def _address(self, target, sender_endpoint):
        ep = self._row("SELECT * FROM endpoints WHERE endpoint_id=?", (sender_endpoint,))
        if not ep: raise HubError("identity_rejected", "unknown sender endpoint")
        if target in ("cc", "cdx"): target = (self._project_for_participant(ep["participant_id"]) or "") + "." + target
        return target
    def _project_for_participant(self, participant_id):
        r = self._row("SELECT p.alias FROM projects p JOIN participants x ON x.project_id=p.project_id WHERE x.participant_id=?", (participant_id,))
        return r[0] if r else None
    def _participant(self, address):
        service = self._row("SELECT * FROM participants WHERE address=? AND project_id IS NULL", (address,))
        if service: return service
        p, role = self._project(address)
        r = self._row("SELECT * FROM participants WHERE address=?", (address,))
        if not r:
            r = self._row("SELECT * FROM participants WHERE project_id=? AND kind=?", (p["project_id"], role))
        if not r: raise HubError("unknown_target", "unknown participant")
        return r
    def _endpoint_for_send(self, participant):
        rows = self.db.execute("SELECT * FROM endpoints WHERE participant_id=? AND retired=0 ORDER BY endpoint_id", (participant["participant_id"],)).fetchall()
        if len(rows) != 1: raise HubError("ambiguous_target" if rows else "no_recipient", "ambiguous target" if rows else "target has no current endpoint")
        if self._now() - rows[0]["last_heartbeat"] > 30:
            # A missed heartbeat is not proof of death. Refuse new delivery until
            # the owner refreshes evidence; do not retire an otherwise live agent.
            raise HubError("endpoint_unavailable", "target liveness needs owner refresh")
        return rows[0]
    def _host_endpoint(self, host, endpoint_id):
        e = self._row("SELECT * FROM endpoints WHERE endpoint_id=?", (endpoint_id,))
        if not e or e["host_id"] != host: raise HubError("identity_rejected", "endpoint is not owned by host")
        if e["retired"]: raise HubError("stale_session", "endpoint is retired")
        return e
    def attest_native(self, req):
        """Persist only owner-host authenticated native conversation evidence."""
        host = self._auth(req)
        ep = self._host_endpoint(host, req.get("endpoint_id"))
        kind, native = req.get("native_kind"), req.get("native_id")
        if ep["platform"] not in ("cc", "cdx") or kind not in ("thread_id", "session_id") or not isinstance(native, str) or not native:
            raise HubError("identity_rejected", "authenticated native identity required")
        old = self._row("SELECT * FROM endpoint_native WHERE endpoint_id=?", (ep["endpoint_id"],))
        if not old and req.get('observed_header') is True and ep['platform'] == 'cdx':
            kinds = self.db.execute(
                '''SELECT DISTINCT n.native_kind FROM endpoint_native n JOIN endpoints e USING(endpoint_id)
                   WHERE e.host_id=? AND e.participant_id=? AND e.platform='cdx' AND n.native_id=?''',
                (host, ep['participant_id'], native)).fetchall()
            if len(kinds) == 1:
                kind = kinds[0]['native_kind']
        if old and (old["native_kind"] != kind or old["native_id"] != native):
            raise HubError("identity_rejected", "endpoint native identity is immutable")
        self.db.execute("INSERT OR IGNORE INTO endpoint_native VALUES(?,?,?)", (ep["endpoint_id"], kind, native))
        if (not old and ep['platform'] == 'cdx' and ep['pane'] and req.get('observed_header') is True
                and req.get('foreground') is True):
            self.db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)",
                            (recipient.foreground_key(host, ep['participant_id']), ep['endpoint_id']))
        return {"endpoint_id": ep["endpoint_id"]}

    def _handoff_native_delivery(self, req, *, dead_owner):
        """Owner-Host transaction core; not exposed by the public Host API.

        dead_owner comes only from the authenticated owner Host's independent PID/start
        observation, never a peer body/public Host caller flag. The owner Host
        gates this path on native capability and independent replacement header.
        Original message rows, notice tokens and content digests stay immutable.
        """
        host = self._auth(req)
        self._tx()
        try:
            old = self._row('SELECT * FROM endpoints WHERE endpoint_id=?', (req.get('old_endpoint'),))
            new = self._host_endpoint(host, req.get('new_endpoint'))
            if (not old or old['host_id'] != host or old['endpoint_id'] == new['endpoint_id']
                    or any(old[k] != new[k] for k in ('participant_id', 'platform'))
                    or new['platform'] != 'cdx' or self._now() - new['last_heartbeat'] > 30
                    or req.get('old_incarnation') != old['incarnation']
                    or req.get('new_incarnation') != new['incarnation']):
                raise HubError('identity_rejected', 'handoff endpoint continuity mismatch')
            markers = [self._row('SELECT * FROM endpoint_native WHERE endpoint_id=?', (ep['endpoint_id'],))
                       for ep in (old, new)]
            if (not all(markers) or any(markers[0][k] != markers[1][k] for k in ('native_kind', 'native_id'))
                    or any(req.get(k) != markers[1][k] for k in ('native_kind', 'native_id'))):
                raise HubError('identity_rejected', 'handoff requires independent matching native attestations')
            identity = {key: req.get(key) for key in ('old_endpoint', 'new_endpoint', 'old_incarnation',
                                                       'new_incarnation', 'native_kind', 'native_id')}
            digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            key = 'native_handoff:' + hashlib.sha256(json.dumps([old['endpoint_id'], old['incarnation']]).encode()).hexdigest()
            prior = self._row('SELECT value FROM metadata WHERE key=?', (key,))
            if prior:
                saved = json.loads(prior[0])
                if saved['digest'] != digest:
                    raise HubError('handoff_conflict', 'old incarnation already handed off elsewhere')
                self._commit()
                return dict(saved['result'], duplicate=True)
            if old['retired']:
                raise HubError('stale_session', 'historical retired originals cannot be revived')
            if (not isinstance(dead_owner, dict)
                    or any(str(dead_owner.get(k)) != str(old[k]) for k in ('endpoint_id', 'incarnation', 'pid', 'pid_start'))
                    or dead_owner.get('reason') not in ('pid_absent', 'pid_start_changed')
                    or (dead_owner['reason'] == 'pid_start_changed'
                        and (dead_owner.get('observed_pid_start') is None
                             or str(dead_owner['observed_pid_start']) == str(old['pid_start'])))):
                raise HubError('identity_rejected', 'independent dead-owner incarnation evidence required')
            others = self.db.execute('SELECT * FROM endpoints WHERE participant_id=? AND retired=0 AND endpoint_id NOT IN (?,?)',
                                     (old['participant_id'], old['endpoint_id'], new['endpoint_id'])).fetchall()
            if any(bool(new['pane']) == bool(ep['pane']) or not self._matching_native(new, ep)
                   for ep in others):
                raise HubError('ambiguous_target', 'another live owner prevents handoff')
            # Read the effective current actor, never rewrite original recipient.
            rows = self.db.execute("SELECT m.*,o.generation AS owner_generation FROM messages m LEFT JOIN native_delivery_owners o ON o.message_id=m.message_id WHERE COALESCE(o.actor_endpoint,m.recipient_endpoint)=? AND (o.message_id IS NULL OR o.actor_incarnation=?) AND m.state IN ('accepted','queued','adapter_received') AND m.expires_at>? AND NOT EXISTS (SELECT 1 FROM messages r JOIN endpoints re ON re.endpoint_id=r.sender_endpoint JOIN endpoint_native rn ON rn.endpoint_id=re.endpoint_id WHERE r.in_reply_to=m.message_id AND r.thread_id=m.thread_id AND (r.sender_endpoint=m.recipient_endpoint OR (re.participant_id=? AND re.host_id=? AND re.platform='cdx' AND rn.native_kind=? AND rn.native_id=?)))",
                                   (old['endpoint_id'], old['incarnation'], self._now(), old['participant_id'], host,
                                    markers[1]['native_kind'], markers[1]['native_id']))
            # Finish reading the actor join before changing it. Retain only
            # bounded-per-row metadata, not another copy of every message body.
            grants = [(row['message_id'], row['recipient_endpoint'], new['endpoint_id'], new['incarnation'],
                       content_digest(dict(row)), (row['owner_generation'] or 0) + 1) for row in rows]
            for grant in grants:
                self.db.execute('INSERT INTO native_delivery_owners VALUES(?,?,?,?,?,?) ON CONFLICT(message_id) DO UPDATE SET actor_endpoint=excluded.actor_endpoint,actor_incarnation=excluded.actor_incarnation,generation=excluded.generation', grant)
            count = len(grants)
            # Late old native_begin_present/receipt recheck retirement while
            # holding this same SQLite write lock, so cannot use an old claim.
            self.db.execute('UPDATE endpoints SET retired=1 WHERE endpoint_id=? AND incarnation=?',
                            (old['endpoint_id'], old['incarnation']))
            result = dict(transferred=count, old_endpoint=old['endpoint_id'], new_endpoint=new['endpoint_id'])
            self.db.execute('INSERT INTO metadata(key,value) VALUES(?,?)',
                            (key, json.dumps(dict(digest=digest, result=result), sort_keys=True)))
            self._commit()
            return result
        except Exception:
            self._rollback()
            raise

    def _native_successor(self, old):
        """Resolve a retired incarnation within its exact native and surface."""
        marker = self._row("SELECT * FROM endpoint_native WHERE endpoint_id=?", (old['endpoint_id'],))
        if not old['retired'] or not marker:
            return None
        rows = self.db.execute("SELECT e.* FROM endpoints e JOIN endpoint_native n ON n.endpoint_id=e.endpoint_id "
            "WHERE e.retired=0 AND e.host_id=? AND e.participant_id=? AND e.platform=? "
            "AND n.native_kind=? AND n.native_id=? AND (e.pane IS NOT NULL)=?",
            (old['host_id'], old['participant_id'], old['platform'], marker['native_kind'], marker['native_id'],
             int(old['pane'] is not None))).fetchall()
        # Heartbeat loss never chooses between two surviving writers.
        if len(rows) != 1 or self._now() - rows[0]['last_heartbeat'] > 30:
            return None
        return rows[0]

    def _matching_native(self, first, second):
        if any(first[key] != second[key] for key in ('host_id', 'participant_id', 'platform')):
            return False
        markers = self.db.execute(
            "SELECT native_kind,native_id FROM endpoint_native WHERE endpoint_id IN (?,?)",
            (first['endpoint_id'], second['endpoint_id'])).fetchall()
        return len(markers) == 2 and tuple(markers[0]) == tuple(markers[1])

    def _same_native_party(self, current, historical_id):
        if current["endpoint_id"] == historical_id:
            return True
        old = self._row("SELECT * FROM endpoints WHERE endpoint_id=?", (historical_id,))
        if not old or current['retired']:
            return False
        # A TUI and its managed app-server can expose the same native chat
        # concurrently. Party identity does not select a delivery surface.
        if (old['platform'] == 'cdx' and bool(old['pane']) != bool(current['pane'])
                and self._matching_native(old, current)):
            return True
        successor = self._native_successor(old)
        return bool(successor and successor['endpoint_id'] == current['endpoint_id'])

    def _presentation_terminal(self, original):
        """Resolve an exact Cdx mailbox to a unique live terminal surface."""
        if original['platform'] != 'cdx':
            return None
        if original['pane']:
            terminal = self._native_successor(original) if original['retired'] else original
        else:
            rows = self.db.execute(
                '''SELECT e.* FROM endpoint_native old
                   JOIN endpoint_native n ON n.native_kind=old.native_kind AND n.native_id=old.native_id
                   JOIN endpoints e ON e.endpoint_id=n.endpoint_id
                   WHERE old.endpoint_id=? AND e.retired=0 AND e.pane IS NOT NULL
                     AND e.host_id=? AND e.participant_id=? AND e.platform='cdx' LIMIT 2''',
                (original['endpoint_id'], original['host_id'], original['participant_id'])).fetchall()
            terminal = rows[0] if len(rows) == 1 else None
        if (terminal and self._now() - terminal['last_heartbeat'] <= 30
                and recipient.presentation_allowed(self, terminal)):
            return terminal
        return None

    def _reply_endpoint(self, historical_id):
        old = self._row("SELECT * FROM endpoints WHERE endpoint_id=?", (historical_id,))
        if not old:
            return old
        terminal = self._presentation_terminal(old)
        if terminal is not None:
            return terminal
        if not old['retired']:
            return old
        participant = self._row("SELECT * FROM participants WHERE participant_id=?", (old["participant_id"],))
        if not participant:
            return None
        if participant["project_id"] is None and participant["kind"] == "openclaw":
            return self._endpoint_for_send(participant)
        return self._native_successor(old)

    def _reply_mailbox(self, historical_id):
        """Keep a reply for a verified conversation while its surface is absent."""
        route = self._reply_endpoint(historical_id)
        if route is not None:
            return route
        old = self._row('SELECT * FROM endpoints WHERE endpoint_id=?', (historical_id,))
        if (old and old['platform'] == 'cdx'
                and self._row('SELECT 1 FROM endpoint_native WHERE endpoint_id=?', (historical_id,))):
            owner = self._row('SELECT host_id FROM participants WHERE participant_id=?', (old['participant_id'],))
            if owner and owner['host_id'] == old['host_id']:
                return old
        return None

    def _tx(self): self.db.execute("BEGIN IMMEDIATE")
    def _commit(self): self.db.execute("COMMIT")
    def _rollback(self):
        if self.db.in_transaction: self.db.execute("ROLLBACK")

    # Public convenience methods mirror dispatch operations for embedders/tests.
    def ping(self):
        return {"maintenance": self._maintenance(), "revision": int(self._row("SELECT value FROM metadata WHERE key='directory_revision'")[0])}
    def directory_list(self):
        now=self._now(); participants=[]
        for x in self.db.execute("SELECT * FROM participants"):
            d=dict(x); eps=[dict(e) for e in self.db.execute("SELECT endpoint_id,host_id,incarnation,last_heartbeat,retired FROM endpoints WHERE participant_id=? AND retired=0",(x["participant_id"],))]; d["endpoints"]=eps; d["online"]=any(not e["retired"] and now-e["last_heartbeat"] <= 30 for e in eps); participants.append(d)
        retired = {r[0] for r in self.db.execute("SELECT alias FROM alias_redirect")}
        projects = [dict(x) for x in self.db.execute("SELECT * FROM projects") if x["alias"] not in retired]
        live = {x["project_id"] for x in projects}; participants = [x for x in participants if x["project_id"] is None or x["project_id"] in live]
        return {"revision": int(self._row("SELECT value FROM metadata WHERE key='directory_revision'")[0]), "projects": projects, "participants": participants, "services": [x for x in participants if x["project_id"] is None]}
    def resolve(self, address):
        return dict(self._participant(address))
    def endpoints_list(self):
        return [dict(x) for x in self.db.execute("SELECT * FROM endpoints")]

    def directory_import(self, req):
        self._auth(req, True); projects, services = req.get("projects", []), req.get("services", [])
        expected = req.get("expected_revision")
        self._tx()
        try:
            rev = int(self._row("SELECT value FROM metadata WHERE key='directory_revision'")[0])
            if expected is not None and int(expected) != rev: raise HubError("revision_conflict", "directory revision changed")
            seen = set()
            for x in projects:
                if not all(x.get(k) for k in ("project_id", "alias", "host_id", "path")): raise HubError("invalid_directory", "project fields required")
                if x["alias"] in seen: raise HubError("directory_conflict", "duplicate alias")
                seen.add(x["alias"])
                old = self._row("SELECT * FROM projects WHERE project_id=?", (x["project_id"],))
                if old and old["alias"] != x["alias"]:
                    self.db.execute("UPDATE participants SET address=? WHERE project_id=? AND kind='cc'", (f"{x['alias']}.cc", x["project_id"]))
                    self.db.execute("UPDATE participants SET address=? WHERE project_id=? AND kind='cdx'", (f"{x['alias']}.cdx", x["project_id"]))
                other = self._row("SELECT project_id FROM projects WHERE alias=?", (x["alias"],))
                if other and other[0] != x["project_id"]: raise HubError("directory_conflict", "alias already assigned")
                if not old and self._row("SELECT 1 FROM alias_history WHERE alias=?", (x["alias"],)): raise HubError("directory_conflict", "historical alias cannot be reused")
                if old and old["alias"] != x["alias"]: self.db.execute("INSERT OR IGNORE INTO alias_history(alias) VALUES(?)", (old["alias"],))
                self.db.execute("INSERT INTO projects(project_id,alias,host_id,path) VALUES(?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET alias=excluded.alias,host_id=excluded.host_id,path=excluded.path", (x["project_id"],x["alias"],x["host_id"],x["path"]))
                for kind in ("cc", "cdx"):
                    aid = f"{x['project_id']}:{kind}"
                    self.db.execute("INSERT OR IGNORE INTO participants(participant_id,project_id,address,host_id,kind) VALUES(?,?,?,?,?)", (aid,x["project_id"],f"{x['alias']}.{kind}",x["host_id"],kind))
            for x in services:
                if not all(x.get(k) for k in ("participant_id","address","host_id","kind")): raise HubError("invalid_directory", "service fields required")
                old = self._row("SELECT * FROM participants WHERE participant_id=?", (x["participant_id"],))
                if old and old["address"] != x["address"]: raise HubError("directory_conflict", "participant address reassignment forbidden")
                self.db.execute("INSERT INTO participants(participant_id,address,host_id,kind) VALUES(?,?,?,?) ON CONFLICT(participant_id) DO UPDATE SET host_id=excluded.host_id", (x["participant_id"],x["address"],x["host_id"],x["kind"]))
            rev += 1; self.db.execute("UPDATE metadata SET value=? WHERE key='directory_revision'", (str(rev),)); self._commit()
            return {"revision": rev}
        except Exception: self._rollback(); raise

    def register(self, req):
        host = self._auth(req); required = ("endpoint_id","participant_id","host_id","session","pane","pid","pid_start","runtime_id","platform")
        if req.get("host_id") != host or not all(k in req for k in required): raise HubError("invalid_endpoint", "endpoint fields required")
        p = self._row("SELECT * FROM participants WHERE participant_id=?", (req["participant_id"],))
        if not p or p["host_id"] != host: raise HubError("identity_rejected", "participant is not owned by host")
        old = self._row("SELECT * FROM endpoints WHERE endpoint_id=?", (req["endpoint_id"],)); now = self._now()
        if old and old["retired"]: raise HubError("stale_session", "retired endpoint cannot be revived")
        if old and any(str(old[k]) != str(req[k]) for k in ("host_id","participant_id","session","pane","pid","pid_start","runtime_id","platform")): raise HubError("identity_rejected", "endpoint identity is immutable")
        inc = old["incarnation"] if old and old["pid_start"] == str(req["pid_start"]) and old["runtime_id"] == req["runtime_id"] else str(uuid.uuid4())
        self.db.execute("INSERT INTO endpoints(endpoint_id,participant_id,host_id,session,pane,pid,pid_start,runtime_id,platform,incarnation,last_heartbeat,retired) VALUES(?,?,?,?,?,?,?,?,?,?,?,0) ON CONFLICT(endpoint_id) DO UPDATE SET participant_id=excluded.participant_id,session=excluded.session,pane=excluded.pane,pid=excluded.pid,pid_start=excluded.pid_start,runtime_id=excluded.runtime_id,platform=excluded.platform,incarnation=excluded.incarnation,last_heartbeat=excluded.last_heartbeat,retired=0", (req["endpoint_id"],req["participant_id"],host,req["session"],req["pane"],req["pid"],str(req["pid_start"]),req["runtime_id"],req["platform"],inc,now))
        raw = req.get('directory_profile')
        profile = {}
        if isinstance(raw, dict):
            for key in ('display_name', 'description', 'model', 'model_source', 'main_side'):
                value = raw.get(key)
                if isinstance(value, str) and 0 < len(value) <= 240 and not any(ord(c) < 32 for c in value):
                    profile[key] = value
            stamp = raw.get('model_observed_at')
            if isinstance(stamp, (int, float)) and 0 < stamp <= now:
                profile['model_observed_at'] = stamp
        self.db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                        ('endpoint_profile:' + req['endpoint_id'], json.dumps(profile)))
        return {"endpoint_id": req["endpoint_id"], "incarnation": inc}

    def _new_message_recipient(self, participant):
        return recipient.new_message_recipient(self, participant)

    def switch_terminal_native(self, req):
        """Publish a verified thread change without altering the old mailbox."""
        host = self._auth(req)
        self._tx()
        try:
            old = self._host_endpoint(host, req.get('old_endpoint'))
            marker = recipient._marker(self, old)
            new_native = req.get('native_id')
            if (old['platform'] != 'cdx' or not old['pane'] or not marker
                    or old['incarnation'] != req.get('old_incarnation')
                    or marker['native_id'] != req.get('old_native_id')
                    or not isinstance(new_native, str)
                    or str(uuid.UUID(new_native)) != new_native or new_native == marker['native_id']):
                raise HubError('identity_rejected', 'current terminal and distinct verified thread required')
            fields = {k: old[k] for k in ('participant_id', 'host_id', 'session', 'pane',
                                         'pid', 'pid_start', 'runtime_id', 'platform')}
            fresh_id = str(uuid.uuid4())
            result = self.register(dict(req, **fields, endpoint_id=fresh_id))
            self.attest_native(dict(req, endpoint_id=fresh_id, native_kind='thread_id', observed_header=True, foreground=True))
            recipient.dispatch(self, dict(req, op='recipient_observe', observed_endpoint=fresh_id))
            self.db.execute('UPDATE endpoints SET retired=1 WHERE endpoint_id=?', (old['endpoint_id'],))
            self._commit()
            return result
        except ValueError:
            self._rollback()
            raise HubError('identity_rejected', 'invalid verified thread ID') from None
        except Exception:
            self._rollback()
            raise

    def target_status(self, req):
        """Owner-side, read-only new-message routing status; never reserve delivery."""
        self._auth(req)
        addresses = req.get('addresses')
        if (not isinstance(addresses, list) or len(addresses) > 1024
                or any(not isinstance(a, str) or not a for a in addresses)
                or len(set(addresses)) != len(addresses)):
            raise HubError('invalid_request', 'unique target addresses required')
        rows = []
        for address in addresses:
            row = {'address': address, 'available': False, 'state': 'unknown_target'}
            try:
                party = self._participant(address)
                if hasattr(self, 'local_id') and party['host_id'] != self.local_id:
                    raise HubError('unknown_target', 'target belongs to another owner')
                row['kind'] = party['kind']
                if self._maintenance() in ('stopped', 'probe'):
                    raise HubError('maintenance', 'ordinary new messages are paused')
                endpoint = self._new_message_recipient(party)
                row.update(available=True, state='ready')
                if endpoint['retired'] or self._now() - endpoint['last_heartbeat'] > 30:
                    row['presentation'] = 'waiting_for_conversation_consumer'
                elif endpoint['platform'] == 'cdx' and not endpoint['pane']:
                    row['presentation'] = 'native_consumer_required'
                elif endpoint['platform'] == 'cdx' and not recipient._marker(self, endpoint):
                    row['presentation'] = 'conversation_unverified'
            except HubError as exc:
                known = {'unknown_target', 'no_recipient', 'ambiguous_target',
                         'endpoint_unavailable', 'identity_rejected', 'maintenance'}
                row['state'] = exc.code if exc.code in known else 'unavailable'
            rows.append(row)
        return {'participants': rows}

    def _target_candidates(self, req, directory):
        host = self._auth(req)
        self._host_endpoint(host, req.get('endpoint_id'))
        scope = req.get('authorized_targets')
        if scope is not None and (not isinstance(scope, list)
                or any(not isinstance(a, str) or not a for a in scope)
                or len(set(scope)) != len(scope)):
            raise HubError('configuration_error', 'invalid sender target scope')
        requested = req.get('addresses')
        if requested is not None and (not isinstance(requested, list)
                or any(not isinstance(a, str) or not a for a in requested)):
            raise HubError('invalid_request', 'target address list required')
        if requested is not None and scope is not None and not set(requested) <= set(scope):
            raise HubError('scope_denied', 'target is outside authorized service policy')
        candidates = {}
        for party in directory['participants']:
            address = party['address']
            if scope is not None and address not in scope: continue
            if requested is not None and address not in requested: continue
            candidates.setdefault(address, []).append(party)
        for address in (requested if requested is not None else scope or []):
            candidates.setdefault(address, [])
        if len(candidates) > 1024:
            raise HubError('configuration_error', 'too many target candidates')
        return candidates

    def target_profile(self, participant):
        """Display-only owner metadata; never a prerequisite for routing."""
        project = self._row('SELECT * FROM projects WHERE project_id=?', (participant['project_id'],))
        sessions = []
        selected = None
        try:
            selected = self._new_message_recipient(participant)['endpoint_id']
        except HubError:
            pass
        for ep in self.db.execute('SELECT * FROM endpoints WHERE participant_id=? AND retired=0', (participant['participant_id'],)):
            stored = self._row('SELECT value FROM metadata WHERE key=?', ('endpoint_profile:' + ep['endpoint_id'],))
            profile = json.loads(stored[0]) if stored else {}
            # A fresh heartbeat is not a fresh model observation.
            stamp = profile.get('model_observed_at')
            profile['model_current'] = bool(isinstance(stamp, (int, float))
                                            and 0 <= self._now() - stamp <= 300)
            sessions.append(dict(profile, session_id=ep['endpoint_id'], session=ep['session'],
                pane=ep['pane'], harness=ep['platform'], last_seen=ep['last_heartbeat'],
                selected=ep['endpoint_id'] == selected))
        chosen = next((e for e in sessions if e['selected']), {})
        return dict(display_name=chosen.get('display_name', participant['address']),
                    entity_type='project_session' if project else 'agent',
                    project=project['alias'] if project else None,
                    repository=Path(project['path']).name if project else None,
                    host=participant['host_id'], harness=chosen.get('harness'),
                    model=chosen.get('model'), model_source=chosen.get('model_source'),
                    model_observed_at=chosen.get('model_observed_at'),
                    model_current=chosen.get('model_current', False),
                    main_side=chosen.get('main_side'), description=chosen.get('description'),
                    sessions=sessions)

    def target_directory(self, req):
        """One authenticated owner snapshot, for bounded federated discovery."""
        self._auth(req)
        addresses = req.get('addresses')
        if addresses is not None and (not isinstance(addresses, list)
                or len(addresses) > 1024 or any(not isinstance(a, str) for a in addresses)):
            raise HubError('invalid_request', 'target address list required')
        directory = self.local_directory() if hasattr(self, 'local_id') else self.directory_list()
        parties = {p['address']: p for p in directory['participants']
                   if addresses is None or p['address'] in addresses}
        rows = self.target_status(dict(req, addresses=sorted(parties)))['participants']
        return {'participants': [dict(r, kind=parties[r['address']]['kind'],
            **self.target_profile(parties[r['address']])) for r in rows]}

    def pane_health(self, req):
        host = self._auth(req)
        if self.config.get('host_id', host) != host:
            raise HubError('unauthorized', 'owner host required')
        if hasattr(self, '_federated_targets'):
            result = self._federated_targets(req, {}, None)
        else:
            result = dict(self.target_directory(req), complete=True, checked_at=self._now())
        rows = []
        for item in result['participants']:
            row = {k: item[k] for k in ('address', 'entity_type', 'state', 'presentation', 'available') if k in item}
            if item.get('entity_type') == 'project_session':
                row['sessions'] = [{k: s.get(k) for k in ('last_seen', 'selected')} for s in item['sessions']]
            elif item.get('state') != 'ambiguous_target':
                continue
            rows.append(row)
        return dict(result, participants=rows)

    def send_targets(self, req):
        candidates = self._target_candidates(req, self.directory_list())
        addresses = [a for a, parties in candidates.items() if len(parties) == 1]
        states = {r['address']: r for r in self.target_status(dict(req, addresses=addresses))['participants']}
        rows = [dict(states[a], kind=parties[0]['kind'], **self.target_profile(parties[0])) if len(parties) == 1 else
                {'address': a, 'kind': 'participant', 'available': False,
                 'state': 'ambiguous_target' if parties else 'unknown_target'}
                for a, parties in sorted(candidates.items())]
        return {'participants': rows, 'checked_at': self._now(), 'complete': True}

    def _authorize_reply_sender(self, sender, original, message):
        return self._same_native_party(sender, original['recipient_endpoint']) or recipient.reply_authorized(self, sender, original, message)

    def submit(self, req, *, prepared=None):
        owned = not self.db.in_transaction
        if owned: self._tx()
        try:
            result = self._submit_unlocked(req)
            if owned: self._commit()
            return result
        except Exception:
            if owned: self._rollback()
            raise

    def _submit_unlocked(self, req):
        host = self._auth(req); msg = req.get("message") or {}; sender = self._host_endpoint(host, msg.get("sender_endpoint"))
        deadline = req.get('pending_deadline')
        if deadline is not None and (type(deadline) not in (int, float) or not self._now() < deadline < float('inf')):
            raise HubError('expired', 'deferred submission deadline elapsed')
        mode = self._maintenance()
        if mode == "stopped": raise HubError("maintenance", "hub delivery is paused")
        body = msg.get("body", "")
        if not isinstance(body, str): raise HubError("invalid_message", "body must be text")
        if any(ord(c) < 32 and c not in "\n\t" for c in body) or "\x7f" in body:
            raise HubError("invalid_message", "terminal control characters are forbidden")
        ttl = int(msg.get("ttl_sec", MAX_TTL));
        if ttl < 1 or ttl > MAX_TTL: raise HubError("invalid_message", "ttl exceeds 24 hours")
        mid, target = msg.get("message_id"), msg.get("target")
        if not mid or (not target and not msg.get("in_reply_to")): raise HubError("invalid_message", "message_id and target required")
        if mode == "probe" and mid not in set(self.config.get("probe_message_ids", [])): raise HubError("maintenance", "only configured probe messages are allowed")
        origin = msg.get('external_origin')
        if 'external_origin' in msg:
            if not self._telegram_origin_active(origin, msg, sender):
                raise HubError('identity_rejected', 'external origin is not authorized')
        identity = {k: msg.get(k) for k in ("thread_id","in_reply_to","sender_endpoint","target","body","kind","ttl_sec")}
        if origin is not None:
            identity['external_origin'] = origin
        canonical = json.dumps(identity, sort_keys=True, separators=(",",":"))
        ph = hashlib.sha256(canonical.encode()).hexdigest(); existing = self._row("SELECT * FROM messages WHERE message_id=?", (mid,))
        if existing:
            if existing["payload_hash"] != ph: raise HubError("id_conflict", "message ID has different payload")
            return {"message_id": mid, "state": existing["state"], "duplicate": True}
        if msg.get("sender_endpoint") != sender["endpoint_id"]: raise HubError("identity_rejected", "sender endpoint mismatch")
        if msg.get("in_reply_to"):
            original = self._row("SELECT * FROM messages WHERE message_id=?", (msg["in_reply_to"],))
            if not original or not self._authorize_reply_sender(sender, original, msg):
                raise HubError("identity_rejected", "reply sender is not original recipient")
            if self._row('SELECT 1 FROM metadata WHERE key=?',
                         ('receive_finished:' + original['recipient_endpoint'] + ':' + original['message_id'],)):
                raise HubError('id_conflict', 'message completed without reply')
            work_row = self._row('SELECT value FROM metadata WHERE key=?',
                ('receive_work:' + original['recipient_endpoint'] + ':' + original['message_id'],))
            if work_row:
                prepared = json.loads(work_row['value']).get('reply')
                committed = prepared and self._row(
                    'SELECT 1 FROM messages WHERE message_id=? AND in_reply_to=? AND body=?',
                    (prepared['submission_id'], original['message_id'], prepared['body']))
                if not committed and (not prepared or prepared['submission_id'] != mid or prepared['body'] != body):
                    raise HubError('id_conflict', 'claimed work requires its immutable prepared reply')
            recipient = self._reply_mailbox(original["sender_endpoint"])
            if not recipient:
                raise HubError("no_recipient", "original sender endpoint is unavailable")
            target = self._row("SELECT address FROM participants WHERE participant_id=?", (recipient["participant_id"],))[0]
            if msg.get("thread_id") and msg["thread_id"] != original["thread_id"]:
                raise HubError("invalid_message", "reply thread must match original")
            msg = dict(msg, thread_id=original["thread_id"])
        else:
            target = self._address(target, sender["endpoint_id"])
            recipient = self._new_message_recipient(self._participant(target))
        check_policy(self.db, sender["endpoint_id"], target, body, self._now(), msg.get("in_reply_to"))
        created = self._now(); expires = created + ttl
        self.db.execute("INSERT INTO messages(message_id,thread_id,in_reply_to,sender_endpoint,target_address,recipient_endpoint,body,kind,created_at,expires_at,payload_hash,external_origin_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (mid,msg.get("thread_id") or mid,msg.get("in_reply_to"),sender["endpoint_id"],target,recipient["endpoint_id"],body,msg.get("kind","chat"),created,expires,ph,json.dumps(origin,sort_keys=True) if origin is not None else None))
        self._validate_admission(mid)
        return {"message_id": mid, "state": "queued"}

    def _mailbox_parties(self, ep):
        parties = [ep['endpoint_id']]
        parties.extend(row['endpoint_id'] for row in self.db.execute(
            'SELECT endpoint_id FROM endpoints WHERE endpoint_id<>? AND participant_id=? AND host_id=? AND platform=?',
            (ep['endpoint_id'], ep['participant_id'], ep['host_id'], ep['platform']))
            if self._same_native_party(ep, row['endpoint_id']))
        return parties

    def inbox(self, req):
        host = self._auth(req)
        ep = self._host_endpoint(host, req.get("endpoint_id"))
        cursor = int(req.get("cursor") or 0)
        limit = min(max(int(req.get("limit", 100)), 1), 100)
        parties = self._mailbox_parties(ep)
        placeholders = ','.join('?' for _ in parties)
        pending_only = req.get('pending_only', False)
        if type(pending_only) is not bool:
            raise HubError('invalid_request', 'pending_only must be boolean')
        if pending_only:
            # Discovery cursors are not unread watermarks. Recover unfinished
            # work from the authoritative rows, including ACKed-but-unanswered.
            rows = self.db.execute(
                "SELECT m.rowid AS sequence,m.* FROM messages m WHERE m.recipient_endpoint=? "
                "AND m.rowid>? AND m.expires_at>? "
                "AND m.state IN ('accepted','queued','adapter_received','dispatching','presented','uncertain') "
                "AND NOT EXISTS (SELECT 1 FROM metadata done WHERE done.key='receive_finished:' || m.recipient_endpoint || ':' || m.message_id) "
                "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.in_reply_to=m.message_id "
                "AND r.sender_endpoint=m.recipient_endpoint) "
                "ORDER BY m.rowid LIMIT ?", (ep['endpoint_id'], cursor, self._now(), limit)).fetchall()
        else:
            rows = self.db.execute("SELECT rowid AS sequence,* FROM messages WHERE recipient_endpoint IN (" + placeholders +
                ") AND rowid>? ORDER BY rowid LIMIT ?", (*parties, cursor, limit)).fetchall()
        errors = []
        out = self.message_views(rows, response_kind="inbox", errors=errors)
        advanced = [m['sequence'] for m in out] + [e['sequence'] for e in errors]
        result = {"messages":out,"next_cursor":max(advanced) if advanced else cursor}
        result.update(self._page_errors(errors))
        self._check_message_response(result)
        return result

    def receive_work(self, req):
        """Durable per-message claim and immutable reply checkpoint."""
        host = self._auth(req)
        action = req.get('action')
        token = req.get('claim_id')
        if action not in ('claim', 'prepare_reply') or not isinstance(token, str) or not 1 <= len(token) <= 128:
            raise HubError('invalid_request', 'action and stable claim_id required')
        self._tx()
        try:
            ep = self._host_endpoint(host, req.get('endpoint_id'))
            msg = self._row('SELECT * FROM messages WHERE message_id=?', (req.get('message_id'),))
            if not msg or msg['recipient_endpoint'] != ep['endpoint_id']:
                raise HubError('identity_rejected', 'recipient required')
            if msg['expires_at'] <= self._now() or msg['state'] not in ('accepted','queued','adapter_received','dispatching','presented','uncertain'):
                raise HubError('expired', 'message no longer eligible')
            if self._row('SELECT 1 FROM metadata WHERE key=?',
                         ('receive_finished:' + ep['endpoint_id'] + ':' + msg['message_id'],)):
                raise HubError('invalid_request', 'work already completed without reply')
            key = 'receive_work:' + ep['endpoint_id'] + ':' + msg['message_id']
            saved = self._row('SELECT value FROM metadata WHERE key=?', (key,))
            work = json.loads(saved['value']) if saved else {}
            if work.get('claim_id') != token and work.get('lease_until', 0) > self._now():
                raise HubError('busy', 'message processing already claimed')
            if action == 'claim':
                work.update(claim_id=token, lease_until=self._now()+300)
            else:
                if work.get('claim_id') != token or work.get('lease_until', 0) <= self._now():
                    raise HubError('stale_session', 'processing claim expired')
                body = req.get('body')
                if (not isinstance(body, str) or not body or len(body.encode()) > MAX_REQUEST//2
                        or any(ord(c) < 32 and c not in '\n\t' for c in body) or '\x7f' in body):
                    raise HubError('invalid_message', 'bounded reply body required')
                if 'reply' in work and work['reply']['body'] != body:
                    raise HubError('id_conflict', 'prepared reply is immutable')
                work.setdefault('reply', {'body': body, 'submission_id': str(uuid.uuid4())})
            self.db.execute('INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)', (key,json.dumps(work)))
            self._commit()
            return dict(message_id=msg['message_id'], **work)
        except Exception:
            self.db.rollback()
            raise

    def receive_finish(self, req):
        """Persist an explicit no-reply decision; ACK alone never completes work."""
        host = self._auth(req)
        self._tx()
        try:
            ep = self._host_endpoint(host, req.get('endpoint_id'))
            msg = self._row('SELECT * FROM messages WHERE message_id=?', (req.get('message_id'),))
            if not msg or msg['recipient_endpoint'] != ep['endpoint_id']:
                raise HubError('identity_rejected', 'recipient required')
            if msg['state'] != 'presented':
                raise HubError('invalid_request', 'read and acknowledge before no-reply completion')
            if self._row('SELECT 1 FROM messages WHERE in_reply_to=? AND sender_endpoint=?',
                         (msg['message_id'], msg['recipient_endpoint'])):
                raise HubError('id_conflict', 'message already has a recipient reply')
            saved = self._row('SELECT value FROM metadata WHERE key=?',
                ('receive_work:' + ep['endpoint_id'] + ':' + msg['message_id'],))
            finished_key = 'receive_finished:' + ep['endpoint_id'] + ':' + msg['message_id']
            if self._row('SELECT 1 FROM metadata WHERE key=?', (finished_key,)):
                self._commit()
                return {'message_id': msg['message_id'], 'decision': 'no_reply'}
            if saved:
                work = json.loads(saved['value'])
                if (work.get('reply') or work.get('claim_id') != req.get('claim_id')
                        or work.get('lease_until', 0) <= self._now()):
                    raise HubError('busy', 'active owner without a prepared reply required')
            key = 'receive_finished:' + ep['endpoint_id'] + ':' + msg['message_id']
            self.db.execute('INSERT OR IGNORE INTO metadata(key,value) VALUES(?,?)',
                            (key, json.dumps({'decision': 'no_reply', 'at': self._now()})))
            self._commit()
            return {'message_id': msg['message_id'], 'decision': 'no_reply'}
        except Exception:
            self.db.rollback()
            raise

    def submission_status(self, req):
        """Sender-only, immutable-envelope check; never performs remote I/O."""
        owner = self._auth(req)
        actor = self._host_endpoint(owner, req.get('endpoint_id'))
        msg = dict(req.get('message') or {})
        if not self._same_native_party(actor, msg.get('sender_endpoint')):
            raise HubError('identity_rejected', 'submission actor mismatch')
        row = self._row('SELECT message_id,state,thread_id,in_reply_to,sender_endpoint,payload_hash FROM messages WHERE message_id=?', (msg.get('message_id'),))
        if not row: return {'found': False}
        if row['sender_endpoint'] != msg.get('sender_endpoint'):
            raise HubError('identity_rejected', 'submission is owned by another sender')
        target = msg.get('target')
        redirect = self._redirect_target(target) if isinstance(target, str) else None
        if redirect: msg['target'] = redirect
        identity = {k: msg.get(k) for k in ('thread_id','in_reply_to','sender_endpoint','target','body','kind','ttl_sec')}
        if 'external_origin' in msg: identity['external_origin'] = msg['external_origin']
        digest = hashlib.sha256(json.dumps(identity,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        if row['payload_hash'] != digest:
            raise HubError('id_conflict', 'submission envelope does not match durable Hub record')
        outbox = self._row('SELECT 1 FROM sqlite_master WHERE type=\'table\' AND name=\'federated_outbox\'')
        pending = bool(outbox and self._row("SELECT 1 FROM federated_outbox WHERE message_id=? AND state IN ('pending','cancel_pending')", (row['message_id'],)))
        receipt = {'message_id': row['message_id'], 'state': row['state'], 'thread_id': row['thread_id'], 'delivery_pending': pending}
        if row['in_reply_to']: receipt['in_reply_to'] = row['in_reply_to']
        return {'found': True, 'receipt': receipt}

    def inbox_notice(self, req):
        """Read-only metadata for a native PostToolUse inbox notice.

        This deliberately does not claim, consume, present, or acknowledge any
        message.  The caller's endpoint is authenticated by the host and only
        the canonical sender address plus a bounded set of message IDs leave
        the hub.
        """
        host = self._auth(req)
        ep = self._host_endpoint(host, req.get("endpoint_id"))
        limit = min(max(int(req.get("limit", 3)), 1), 3)
        try:
            cursor = int(req.get("cursor") or 0)
        except (TypeError, ValueError):
            cursor = 0
        cursor = max(cursor, 0)
        parties = self._mailbox_parties(ep)
        placeholders = ','.join('?' for _ in parties)
        rows = self.db.execute(
            "SELECT m.rowid AS sequence, m.message_id, m.state, m.kind, m.created_at, "
            "p.address AS sender_address "
            "FROM messages m JOIN endpoints e ON e.endpoint_id=m.sender_endpoint "
            "JOIN participants p ON p.participant_id=e.participant_id "
            f"WHERE m.recipient_endpoint IN ({placeholders}) AND m.rowid>? "
            "AND m.state IN ('accepted','queued','adapter_received','dispatching','uncertain') "
            "AND NOT EXISTS (SELECT 1 FROM messages reply "
            "WHERE reply.in_reply_to=m.message_id "
            f"AND reply.sender_endpoint IN ({placeholders})) "
            "AND m.expires_at>? ORDER BY m.rowid LIMIT ?",
            (*parties, cursor, *parties, self._now(), limit),
        ).fetchall()
        return {"messages": [dict(row) for row in rows],
                "next_cursor": rows[-1]["sequence"] if rows else cursor}

    def outbox(self, req):
        """Messages this participant sent that have not reached a final state.

        Metadata only (no body). Covers every endpoint incarnation of the sender so a
        restart does not hide earlier sends. The state shown is this hub's copy: for a
        recipient on another host the owning host holds the truth.
        """
        host = self._auth(req)
        ep = self._host_endpoint(host, req.get("endpoint_id"))
        now = self._now(); limit = min(max(int(req.get("limit", 200)), 1), 500)
        rows = self.db.execute(
            "SELECT m.message_id, m.target_address, m.state, m.created_at, m.expires_at, "
            "e.host_id AS recipient_host_id, p.kind AS recipient_kind "
            "FROM messages m "
            "LEFT JOIN endpoints e ON e.endpoint_id=m.recipient_endpoint "
            "LEFT JOIN participants p ON p.participant_id=e.participant_id "
            "WHERE m.sender_endpoint IN (SELECT endpoint_id FROM endpoints WHERE participant_id=?) "
            "AND m.expires_at>? AND m.created_at>? "
            "AND m.state IN ('accepted','queued','adapter_received','dispatching','uncertain') "
            "ORDER BY m.created_at LIMIT ?",
            (ep["participant_id"], now, now - 7 * 86400, limit)).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            owner = item.get("recipient_host_id") == host
            item.update(state_scope="recipient_owner" if owner else "local_copy", owner_verified=owner)
            items.append(item)
        return {"messages": items, "now": now}

    def _check_message_response(self, result):
        # The host uses default JSON separators; this also bounds the smaller
        # compact hub frame. Include the success envelope and trailing newline.
        if len((json.dumps(success(result), ensure_ascii=False) + "\n").encode()) > MAX_REQUEST:
            raise HubError("response_too_large", "message response exceeds wire limit")

    def _validate_admission(self, message_id):
        """Do not commit an original whose full body cannot be consumed."""
        row = self._row('SELECT rowid AS sequence,* FROM messages WHERE message_id=?', (message_id,))
        try:
            item = self.message_views([row], response_kind='query')[0]
            response = self.response_evidence(row)
            item.update(response)
            item['delivery_summary'] = self.delivery_summary(row, response)
            item['reader_is_recipient'] = True
            # Reserve a small envelope allowance for later receipt/actor metadata,
            # not a blanket byte cap on otherwise deliverable message bodies.
            view = {'messages': [item], 'next_cursor': 9223372036854775807}
            if len((json.dumps(success(view), ensure_ascii=False) + '\n').encode()) > MAX_REQUEST - 2048:
                raise HubError('response_too_large', 'message response exceeds wire limit')
        except HubError as exc:
            if exc.code != 'response_too_large': raise
            raise HubError('invalid_message', 'message cannot fit the response wire limit') from None

    @staticmethod
    def _page_errors(errors):
        if not errors: return {}
        return dict(message_errors=errors[:4], message_error_count=len(errors))

    def message_views(self, rows, response_kind="messages", *, errors=None):
        out = []
        size = 0
        for row in rows:
            item = dict(row)
            owner = self._row('SELECT o.*,n.native_kind,n.native_id FROM native_delivery_owners o JOIN endpoint_native n ON n.endpoint_id=o.actor_endpoint WHERE o.message_id=?', (item['message_id'],))
            if owner:
                item['delivery_actor'] = dict(endpoint_id=owner['actor_endpoint'], incarnation=owner['actor_incarnation'],
                    native_kind=owner['native_kind'], native_id=owner['native_id'], generation=owner['generation'],
                    original_recipient=owner['original_recipient'], content_hash=owner['content_hash'])
                if self._terminal_delivery(item['message_id']):
                    item['delivery_actor']['route'] = 'terminal'
            encoded_origin = item.pop('external_origin_json', None)
            if encoded_origin is not None:
                try:
                    origin = json.loads(encoded_origin)
                    sender = self._row('SELECT * FROM endpoints WHERE endpoint_id=?', (item['sender_endpoint'],))
                    active = self._telegram_origin_active(origin, item, sender)
                    item['external_origin'] = origin
                    item['origin_binding_active'] = active
                except (ValueError, TypeError, KeyError):
                    item['origin_binding_active'] = False
            q = self._row("SELECT p.address FROM participants p JOIN endpoints e ON e.participant_id=p.participant_id WHERE e.endpoint_id=?", (item["sender_endpoint"],))
            item["sender_address"] = q[0] if q else None
            encoded = len(json.dumps(item, ensure_ascii=False).encode())
            if size + encoded > 200000:
                result = item if response_kind == "query" else {"messages": [item]}
                if response_kind == "inbox": result["next_cursor"] = item["sequence"]
                try:
                    self._check_message_response(result)
                except HubError as exc:
                    if exc.code != 'response_too_large' or errors is None: raise
                    errors.append(dict(message_id=item['message_id'], sequence=item.get('sequence', 0),
                                       error='response_too_large'))
                    continue
                if out: break
                out.append(item)
                break
            out.append(item); size += encoded
        return out

    def _delivery_actor(self, msg, ep, *, native=False):
        """Validate current delivery right without changing immutable origin."""
        owner = self._row('SELECT * FROM native_delivery_owners WHERE message_id=?', (msg['message_id'],))
        if owner:
            if (owner['original_recipient'] != msg['recipient_endpoint']
                    or owner['actor_endpoint'] != ep['endpoint_id']
                    or owner['actor_incarnation'] != ep['incarnation']
                    or owner['content_hash'] != content_digest(dict(msg))):
                raise HubError('identity_rejected', 'current native delivery owner mismatch')
            if not native and not self._terminal_delivery(msg['message_id']):
                raise HubError('identity_rejected', 'transferred originals require native presentation')
        elif msg['recipient_endpoint'] != ep['endpoint_id']:
            raise HubError('unauthorized', 'only current recipient may present')
        return owner

    def _terminal_delivery(self, message_id):
        return self._row('SELECT 1 FROM metadata WHERE key=?', ('terminal_delivery:' + message_id,)) is not None

    def _actor_reservation(self, msg, ep, owner, req):
        marker = self._row('SELECT * FROM endpoint_native WHERE endpoint_id=?', (ep['endpoint_id'],))
        if (not marker or ep['platform'] != 'cdx'
                or req.get('incarnation') != ep['incarnation']
                or any(req.get(k) != marker[k] for k in ('native_kind', 'native_id'))):
            raise HubError('identity_rejected', 'transferred receipt requires current native binding')
        value = dict(endpoint_id=ep['endpoint_id'], incarnation=ep['incarnation'],
                     native_kind=marker['native_kind'], native_id=marker['native_id'],
                     content_hash=owner['content_hash'], generation=owner['generation'])
        key = 'native_actor_reserved:' + hashlib.sha256(msg['message_id'].encode()).hexdigest()
        return key, json.dumps(value, sort_keys=True)

    def native_pending(self, req, *, drain=False):
        """Coalesced wake generation derived atomically from existing mailbox rows.

        No second queue: insertion rowid is the pending sequence. A drain is
        notification bookkeeping, never body consumption or work completion.
        """
        host = self._auth(req)
        expected = req.get('generation')
        if drain and (type(expected) is not int or not 0 <= expected <= 9223372036854775807):
            raise HubError('invalid_request', 'invalid pending generation')
        self._tx()
        try:
            ep = self._host_endpoint(host, req.get('endpoint_id'))
            marker = self._row('SELECT * FROM endpoint_native WHERE endpoint_id=?', (ep['endpoint_id'],))
            if (not marker or ep['platform'] not in ('cdx', 'cc')
                    or req.get('incarnation') != ep['incarnation']
                    or req.get('native_kind') != marker['native_kind']
                    or req.get('native_id') != marker['native_id']):
                raise HubError('identity_rejected', 'pending native binding mismatch')
            generation = self._row('SELECT COALESCE(MAX(m.rowid),0) FROM messages m LEFT JOIN native_delivery_owners o ON o.message_id=m.message_id WHERE COALESCE(o.actor_endpoint,m.recipient_endpoint)=? AND (o.message_id IS NULL OR o.actor_incarnation=?)',
                                   (ep['endpoint_id'], ep['incarnation']))[0]
            now = self._now()
            oldest = self._row("SELECT MIN(m.created_at) FROM messages m LEFT JOIN native_delivery_owners o ON o.message_id=m.message_id WHERE COALESCE(o.actor_endpoint,m.recipient_endpoint)=? AND (o.message_id IS NULL OR o.actor_incarnation=?) AND expires_at>? AND state IN ('accepted','queued','adapter_received') AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.in_reply_to=m.message_id AND r.sender_endpoint=COALESCE(o.actor_endpoint,m.recipient_endpoint))",
                               (ep['endpoint_id'], ep['incarnation'], now))[0]
            pending = oldest is not None
            key = 'native_drained:' + ep['endpoint_id']
            saved = self._row('SELECT value FROM metadata WHERE key=?', (key,))
            drained_generation = int(saved[0]) if saved else 0
            cleared = False
            # BEGIN IMMEDIATE serializes this comparison with insert. New arrival
            # after the empty snapshot cannot be cleared by the older generation.
            if drain and expected == generation and not pending:
                self.db.execute('INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                (key, str(generation)))
                drained_generation = generation
                cleared = True
            result = dict(generation=generation, drained_generation=drained_generation,
                          pending=pending, wake_needed=pending,
                          oldest_pending_age_seconds=max(0.0, now - oldest) if pending else None)
            if drain: result['cleared'] = cleared
            self._commit()
            return result
        except Exception:
            self._rollback()
            raise
    def _telegram_origin_active(self, origin, message, sender):
        try:
            try:
                from .telegram_ingress import TelegramOwnerBinding, validate_origin
            except ImportError:
                from telegram_ingress import TelegramOwnerBinding, validate_origin
            if not sender or not isinstance(origin, dict):
                return False
            settings = self.config.get('telegram_ingress_bindings', {}).get(origin.get('binding_id'))
            if (not isinstance(settings, dict) or settings.get('host_id') != sender['host_id']
                    or settings.get('participant_id') != sender['participant_id']):
                return False
            binding = TelegramOwnerBinding(**settings['owner_binding'])
            validate_origin(origin, message, binding, now=self._now())
            return True
        except (ValueError, TypeError, KeyError):
            return False

    def claim(self, req):
        host=self._auth(req)
        if self._maintenance() == "stopped": raise HubError("maintenance", "hub delivery is paused")
        now=self._now()
        after = req.get('after_sequence')
        if after is not None and (type(after) is not int or after < 0 or after > 9223372036854775807):
            raise HubError('invalid_request', 'invalid claim sequence')
        self._tx()
        try:
            ep=self._host_endpoint(host,req.get("endpoint_id"))
            if not recipient.presentation_allowed(self, ep):
                raise HubError('endpoint_unavailable', 'another surface holds this native MSG consumer fence')
            origins = [ep['endpoint_id']]
            terminal_follow = req.get('terminal_follow') is True
            if (req.get('native_follow') is True or terminal_follow) and ep['platform'] == 'cdx' and ep['pane']:
                historical = self.db.execute(
                    '''SELECT e.* FROM endpoint_native n JOIN endpoints e USING(endpoint_id)
                       JOIN endpoint_native current ON current.native_kind=n.native_kind AND current.native_id=n.native_id
                       WHERE current.endpoint_id=? AND e.host_id=? AND e.participant_id=?
                         AND e.platform='cdx' AND (e.retired=1 OR e.pane IS NULL)''',
                    (ep['endpoint_id'], host, ep['participant_id'])).fetchall()
                for original in historical:
                    terminal = self._presentation_terminal(original)
                    if terminal and terminal['endpoint_id'] == ep['endpoint_id']:
                        origins.append(original['endpoint_id'])
            limit=min(max(int(req.get("limit",100)),1),1000)
            # Optional keyset scan on the existing immutable insertion sequence.
            # Default callers retain their historical created-at ordering.
            boundary = ' AND m.rowid>?' if after is not None else ''
            order = 'm.rowid' if after is not None else 'm.created_at,m.message_id'
            origins_sql = ','.join('?' for _ in origins)
            params = (*origins, *origins, now) + ((after,) if after is not None else ()) + (limit,)
            rows = self.db.execute(
                'SELECT m.rowid AS sequence,m.* FROM messages m '
                'LEFT JOIN native_delivery_owners o ON o.message_id=m.message_id '
                'LEFT JOIN endpoints actor ON actor.endpoint_id=o.actor_endpoint '
                f'WHERE ((o.message_id IS NULL AND m.recipient_endpoint IN ({origins_sql})) '
                f'OR (o.actor_endpoint IN ({origins_sql}) AND o.actor_incarnation=actor.incarnation)) '
                "AND m.expires_at>? AND m.state IN ('accepted','queued','adapter_received') "
                'AND NOT EXISTS (SELECT 1 FROM messages reply WHERE reply.in_reply_to=m.message_id '
                'AND reply.sender_endpoint=COALESCE(o.actor_endpoint,m.recipient_endpoint))'
                + boundary + ' ORDER BY ' + order + ' LIMIT ?', params).fetchall()
            scanned_sequence = rows[-1]['sequence'] if rows else 0
            if self._maintenance() == "probe": rows=[r for r in rows if r["message_id"] in set(self.config.get("probe_message_ids", []))]
            eligible = []
            for row in rows:
                owner = self._row('SELECT actor_endpoint FROM native_delivery_owners WHERE message_id=?',
                                  (row['message_id'],))
                actor_id = owner['actor_endpoint'] if owner else row['recipient_endpoint']
                if actor_id != ep['endpoint_id']:
                    if self.response_evidence(row)['response_state'] == 'recipient_replied':
                        continue
                    terminal_route = self._terminal_delivery(row['message_id'])
                    if owner and terminal_follow and not terminal_route:
                        continue  # Never downgrade an existing native reservation route.
                    self.db.execute('INSERT INTO native_delivery_owners VALUES(?,?,?,?,?,1) '
                        'ON CONFLICT(message_id) DO UPDATE SET actor_endpoint=excluded.actor_endpoint, '
                        'actor_incarnation=excluded.actor_incarnation,generation=generation+1 '
                        'WHERE actor_endpoint<>excluded.actor_endpoint',
                        (row['message_id'], row['recipient_endpoint'], ep['endpoint_id'],
                         ep['incarnation'], content_digest(dict(row))))
                    if terminal_follow and not owner:
                        self.db.execute('INSERT INTO metadata VALUES(?,?)',
                                        ('terminal_delivery:' + row['message_id'], '1'))
                eligible.append(row)
            errors = []
            rows=self.message_views(eligible, errors=errors)
            for r in rows: self.db.execute("UPDATE messages SET state='adapter_received',adapter_received_at=? WHERE message_id=?",(now,r["message_id"]))
            self._commit()
        except Exception:
            self._rollback(); raise
        result = {"messages": rows, **self._page_errors(errors)}
        if after is not None:
            advanced = [r['sequence'] for r in rows] + [e['sequence'] for e in errors]
            result['next_sequence'] = max(advanced) if advanced else scanned_sequence
        return result

    def receipt(self, req):
        """Serialize receipt state and owner validation with cancel/retirement."""
        host = self._auth(req)
        state = req.get("state")
        if state not in ("presented", "uncertain", "stale_session", "rejected"):
            raise HubError("invalid_receipt", "invalid receipt state")
        self._tx()
        try:
            msg = self._row("SELECT * FROM messages WHERE message_id=?", (req.get("message_id"),))
            if not msg:
                raise HubError("not_found", "message not found")
            ep = self._host_endpoint(host, req.get("endpoint_id"))
            explicit_ack = req.get('explicit_ack') is True and state == 'presented'
            if explicit_ack:
                if not self._same_native_party(ep, msg['recipient_endpoint']):
                    raise HubError('identity_rejected', 'only the authenticated recipient may acknowledge')
                owner = None
            else:
                owner = self._delivery_actor(msg, ep, native=True)
            if owner and not self._terminal_delivery(msg['message_id']):
                key, expected = self._actor_reservation(msg, ep, owner, req)
                saved = self._row('SELECT value FROM metadata WHERE key=?', (key,))
                if state == 'presented' and (not saved or saved[0] != expected):
                    raise HubError('invalid_receipt', 'transferred presentation requires native reservation')
            current = msg["state"]
            if current in ("cancelled", "expired", "stale_session", "rejected"):
                if state != current:
                    raise HubError("terminal_message", "terminal message cannot be presented")
                self._commit()
                return {"message_id": msg["message_id"], "state": current}
            if current == "presented" and state != "presented":
                raise HubError("invalid_receipt", "receipt state cannot move backwards")
            self.db.execute("INSERT OR REPLACE INTO receipts(message_id,state,evidence,at) VALUES(?,?,?,?)",
                            (msg["message_id"], state, req.get("evidence"), self._now()))
            self.db.execute("UPDATE messages SET state=? WHERE message_id=?", (state, msg["message_id"]))
            self.db.execute('DELETE FROM metadata WHERE key=?', ('terminal_reservation:' + msg['message_id'],))
            self._commit()
            return {"message_id": msg["message_id"], "state": state}
        except Exception:
            self._rollback()
            raise

    def begin_present(self, req, *, native=False):
        """Serialize irreversible adapter presentation against sender cancellation."""
        host = self._auth(req)
        self._tx()
        try:
            ep = self._host_endpoint(host, req.get("endpoint_id"))
            msg = self._row("SELECT * FROM messages WHERE message_id=?", (req.get("message_id"),))
            if not msg: raise HubError("not_found", "message not found")
            owner = self._delivery_actor(msg, ep, native=native)
            if not recipient.presentation_allowed(self, ep):
                raise HubError('endpoint_unavailable', 'MSG presentation surface was revoked')
            if native:
                if owner and self._terminal_delivery(msg['message_id']):
                    raise HubError('identity_rejected', 'terminal delivery route is already assigned')
                marker = self._row("SELECT * FROM endpoint_native WHERE endpoint_id=?", (ep["endpoint_id"],))
                if (ep["platform"] not in ("cdx", "cc") or not marker
                        or any(not isinstance(req.get(k), str) or not req[k]
                               for k in ("incarnation", "native_kind", "native_id", "content_hash"))
                        or req["incarnation"] != ep["incarnation"]
                        or req["native_kind"] != marker["native_kind"]
                        or req["native_id"] != marker["native_id"]
                        or req["content_hash"] != content_digest(dict(msg))):
                    raise HubError("identity_rejected", "native presentation binding or content mismatch")
                mode = self._maintenance()
                if mode == "stopped" or (mode == "probe" and msg["message_id"] not in set(self.config.get("probe_message_ids", []))):
                    raise HubError("maintenance", "native presentation is paused")
            if msg["state"] not in ("accepted", "queued", "adapter_received"):
                raise HubError("presentation_unavailable", "message is terminal or presentation has already begun")
            if msg["expires_at"] <= self._now():
                raise HubError("expired", "message expired before presentation")
            if self._row("SELECT 1 FROM messages WHERE in_reply_to=? AND sender_endpoint IN (?,?) LIMIT 1", (msg["message_id"], msg["recipient_endpoint"], ep["endpoint_id"])):
                raise HubError("presentation_unavailable", "recipient already replied to message")
            self.db.execute("UPDATE messages SET state='dispatching' WHERE message_id=?", (msg["message_id"],))
            if native and owner:
                key, value = self._actor_reservation(msg, ep, owner, req)
                self.db.execute('INSERT INTO metadata(key,value) VALUES(?,?)', (key, value))
            result = {"message_id": msg["message_id"], "state": "dispatching"}
            if native:
                result.update(content_hash=req["content_hash"], endpoint_id=ep["endpoint_id"],
                              incarnation=ep["incarnation"], native_kind=marker["native_kind"], native_id=marker["native_id"])
            elif req.get('terminal_recheck') is True:
                token = req.get('terminal_reservation', str(uuid.uuid4()))
                if not isinstance(token, str) or not re.fullmatch(r'[0-9a-f-]{36}', token):
                    raise HubError('invalid_status', 'terminal reservation ID required')
                binding = json.dumps([host, ep['endpoint_id'], ep['incarnation'], token])
                self.db.execute('INSERT INTO metadata(key,value) VALUES(?,?)',
                                ('terminal_reservation:' + msg['message_id'], binding))
                result['terminal_reservation'] = token
            self._commit()
            return result
        except Exception:
            self._rollback(); raise

    def defer_unwritten_terminal(self, req):
        """Release only the exact adapter reservation that never touched the pane."""
        host = self._auth(req)
        mid, token, reason = (req.get(k) for k in ('message_id', 'terminal_reservation', 'reason'))
        if (not isinstance(mid, str) or not isinstance(token, str)
                or reason not in ('draft_protected', 'endpoint_unavailable')):
            raise HubError('invalid_status', 'exact unwritten terminal reservation required')
        key = 'terminal_reservation:' + mid
        self._tx()
        try:
            msg = self._row('SELECT state FROM messages WHERE message_id=?', (mid,))
            saved = self._row('SELECT value FROM metadata WHERE key=?', (key,))
            expected = json.dumps([host, req.get('endpoint_id'), req.get('incarnation'), token])
            if not msg or msg['state'] != 'dispatching' or not saved or saved[0] != expected:
                raise HubError('presentation_unavailable', 'terminal reservation already changed')
            self.db.execute("UPDATE messages SET state='adapter_received' WHERE message_id=?", (mid,))
            evidence = json.dumps(dict(delivery_reason=reason, endpoint_id=req['endpoint_id'],
                                       incarnation=req['incarnation']))
            self.db.execute('INSERT OR REPLACE INTO receipts(message_id,state,evidence,at) VALUES(?,?,?,?)',
                            (mid, 'adapter_received', evidence, self._now()))
            self.db.execute('DELETE FROM metadata WHERE key=?', (key,))
            self._commit()
            return {'message_id': mid, 'state': 'adapter_received'}
        except Exception:
            self._rollback()
            raise

    def cancel(self, req):
        """Cancel only before presentation starts; cancellation never stops a task."""
        host = self._auth(req)
        self._tx()
        try:
            ep = self._host_endpoint(host, req.get("endpoint_id"))
            msg = self._row("SELECT * FROM messages WHERE message_id=?", (req.get("message_id"),))
            if not msg: raise HubError("not_found", "message not found")
            if msg["sender_endpoint"] != ep["endpoint_id"]:
                raise HubError("unauthorized", "only original sender may cancel")
            if msg["state"] not in ("accepted", "queued", "adapter_received", "cancelled"):
                raise HubError("too_late", "presentation started or message is terminal; execution is not cancelled")
            self.db.execute("UPDATE messages SET state='cancelled' WHERE message_id=?", (msg["message_id"],))
            self._commit()
            return {"message_id": msg["message_id"], "state": "cancelled"}
        except Exception:
            self._rollback(); raise

    def delivery_status(self, req):
        host = self._auth(req)
        ep = self._host_endpoint(host, req.get("endpoint_id"))
        msg = self._row("SELECT * FROM messages WHERE message_id=?", (req.get("message_id"),))
        if not msg: raise HubError("not_found", "message not found")
        self._delivery_actor(msg, ep, native=True)
        reason = req.get("reason")
        if reason not in WAIT_REASONS:
            raise HubError("invalid_status", "invalid delivery reason")
        if msg["state"] not in ("accepted", "queued", "adapter_received"):
            return {"message_id": msg["message_id"], "state": msg["state"]}
        evidence = dict(delivery_reason=reason, endpoint_id=ep['endpoint_id'], incarnation=ep['incarnation'])
        native = req.get('native_observation')
        if reason.startswith('native_'):
            marker = self._row('SELECT * FROM endpoint_native WHERE endpoint_id=?', (ep['endpoint_id'],))
            if (not isinstance(native, dict) or not marker
                    or native.get('incarnation') != ep['incarnation']
                    or any(native.get(k) != marker[k] for k in ('native_kind', 'native_id'))
                    or any(not isinstance(native.get(k), str) or not 1 <= len(native[k]) <= 128
                           for k in ('attempt', 'generation'))):
                raise HubError('identity_rejected', 'native diagnostic binding mismatch')
            evidence['native_observation'] = {k: native[k] for k in
                ('incarnation', 'native_kind', 'native_id', 'attempt', 'generation')}
        self.db.execute("INSERT OR REPLACE INTO receipts(message_id,state,evidence,at) VALUES(?,?,?,?)",
                        (msg["message_id"], msg["state"], json.dumps(evidence), self._now()))
        return {"message_id": msg["message_id"], "state": msg["state"], "delivery_reason": reason}

    def response_evidence(self, message):
        # A linked row alone is not proof of a response by the pinned recipient.
        owner = self._row('SELECT actor_endpoint FROM native_delivery_owners WHERE message_id=?', (message['message_id'],))
        current = owner['actor_endpoint'] if owner else message['recipient_endpoint']
        # Historical evidence, not a live routing/authorization decision. Native
        # attestations are immutable; retirement must not erase an accepted reply.
        def party(column):
            return f"""({column}=? OR EXISTS (
                SELECT 1 FROM endpoints old JOIN endpoints reply
                  ON reply.endpoint_id={column}
                JOIN endpoint_native n ON n.endpoint_id=old.endpoint_id
                JOIN endpoint_native r ON r.endpoint_id=reply.endpoint_id
                WHERE old.endpoint_id=? AND old.host_id=reply.host_id
                  AND old.participant_id=reply.participant_id
                  AND old.platform=reply.platform
                  AND n.native_kind=r.native_kind AND n.native_id=r.native_id))"""
        args = (message['message_id'], message['thread_id'], current,
                message['recipient_endpoint'], message['recipient_endpoint'],
                message['message_id'],
                message['sender_endpoint'], message['sender_endpoint'])
        where = ('in_reply_to=? AND thread_id=? AND (sender_endpoint=? OR '
                 + party('sender_endpoint') + ' OR EXISTS (SELECT 1 FROM metadata WHERE '
                 "key='federated_reply_party:'||messages.message_id AND value=?)) AND "
                 + party('recipient_endpoint'))
        count = self._row('SELECT COUNT(*) AS n FROM messages WHERE ' + where, args)['n']
        ids = [row['message_id'] for row in self.db.execute(
            'SELECT message_id FROM messages WHERE ' + where + ' ORDER BY created_at,message_id LIMIT 20', args)]
        recovery_ids = [r[0] for r in self.db.execute('SELECT message_id FROM message_recovery_replies '
                       'WHERE original_id=? ORDER BY message_id LIMIT 20', (message['message_id'],))]
        return {'recipient_reply_count': count, 'recipient_reply_message_ids': ids,
                'response_state': 'recipient_replied' if count else 'unconfirmed',
                'authorized_recovery_reply_ids': recovery_ids}

    def delivery_summary(self, message, response):
        """Read-only lifecycle projection; never rewrite uncertain delivery effects."""
        state = message['state']
        now = self._now()
        elapsed = message['expires_at'] <= now
        receipt = self._row('SELECT state,evidence,at FROM receipts WHERE message_id=?', (message['message_id'],))
        owner = self._row('SELECT actor_endpoint,actor_incarnation FROM native_delivery_owners WHERE message_id=?', (message['message_id'],))
        actor_id = owner['actor_endpoint'] if owner else message['recipient_endpoint']
        endpoint = self._row('SELECT * FROM endpoints WHERE endpoint_id=?', (actor_id,))
        if owner and endpoint and owner['actor_incarnation'] != endpoint['incarnation']:
            endpoint = None
        presented = state == 'presented' or bool(receipt and receipt['state'] == 'presented')
        replied = response['response_state'] == 'recipient_replied'
        terminal = state in ('cancelled', 'expired', 'rejected', 'stale_session')
        lifecycle = state if terminal else ('ttl_elapsed' if elapsed else 'active')
        eligible = bool(endpoint and not endpoint['retired'] and not elapsed
                        and state in ('accepted', 'queued', 'adapter_received')
                        and not presented and not replied)
        if terminal:
            status, reason = 'action_required', state + ('_with_reply' if replied else '')
        elif replied:
            status, reason = 'recipient_replied', 'ttl_elapsed_with_reply' if elapsed else 'recipient_replied'
        elif presented:
            status, reason = 'presentation_confirmed', 'receipt_confirmed'
        elif elapsed:
            status = 'action_required'
            reason = ('ttl_elapsed_outcome_unknown' if state in ('dispatching', 'uncertain')
                      else 'ttl_elapsed_before_presentation')
        elif state == 'uncertain':
            status, reason = 'action_required', 'presentation_outcome_unknown'
        elif state in ('accepted', 'queued', 'adapter_received') and endpoint and endpoint['platform'] == 'cdx' and (
                (not endpoint['pane'] or endpoint['retired'] or now - endpoint['last_heartbeat'] > 30) and
                self._row('SELECT 1 FROM endpoint_native WHERE endpoint_id=?', (actor_id,))):
            status, reason = 'waiting', 'waiting_for_conversation_consumer'
        elif not endpoint or endpoint['retired']:
            status, reason = 'action_required', 'pinned_recipient_unavailable'
        else:
            status, reason = 'waiting', 'presentation_in_progress' if state == 'dispatching' else 'pending'
        observed_at = None
        if status == 'waiting' and receipt and receipt['state'] == state and receipt['at'] <= now:
            observed = _receipt_reason(receipt)
            try: evidence = json.loads(receipt['evidence'])
            except (ValueError, TypeError): evidence = {}
            bound = (isinstance(evidence, dict) and endpoint
                     and evidence.get('endpoint_id') == actor_id
                     and evidence.get('incarnation') == endpoint['incarnation'])
            if bound and observed and observed.startswith('native_'):
                marker = self._row('SELECT * FROM endpoint_native WHERE endpoint_id=?', (actor_id,))
                native = evidence.get('native_observation')
                bound = bool(marker and isinstance(native, dict)
                             and native.get('incarnation') == endpoint['incarnation']
                             and all(native.get(k) == marker[k] for k in ('native_kind', 'native_id')))
            if bound and observed in WAIT_REASONS:
                reason, observed_at = observed, receipt['at']
        return {'status': status, 'lifecycle': lifecycle, 'reason': reason,
                'pending_age_seconds': max(0.0, now - message['created_at']) if status == 'waiting' else None,
                'reason_observed_at': observed_at,
                'ttl_elapsed': elapsed, 'presentation_confirmed': presented,
                'new_presentation_eligible': eligible}

    def diagnose(self, req, authenticated_party=None):
        host=self._auth(req)
        try:
            message=self._row('SELECT rowid AS sequence,message_id,thread_id,state,sender_endpoint,recipient_endpoint,created_at,expires_at,adapter_received_at FROM messages WHERE message_id=?',(req.get('message_id'),))
        except (OSError, sqlite3.Error) as exc:
            classified = resource_error(exc, 'outcome_query')
            if classified: raise classified from None
            raise HubError('unavailable', 'delivery metadata unavailable') from None
        if not message:raise HubError('not_found','message not found')
        operator=req.get('operator_diagnostic') is True and host in self.config.get('diagnostic_hosts',[])
        if authenticated_party is not None:
            if (authenticated_party['host_id'] != host or authenticated_party['endpoint_id'] not in
                    (message['sender_endpoint'], message['recipient_endpoint'])):
                raise HubError('unauthorized', 'diagnostic proof is not a pinned party')
        elif not operator:
            ep=self._host_endpoint(host,req.get('endpoint_id'))
            if not any(self._same_native_party(ep, party) for party in (message['sender_endpoint'], message['recipient_endpoint'])):
                raise HubError('unauthorized','delivery metadata requires party or configured operator permission')
        result=dict(message)
        response = self.response_evidence(message)
        result.update(response)
        result['delivery_summary'] = self.delivery_summary(message, response)
        result['diagnostic_host_id']=self.config.get('host_id',host)
        receipt=self._row('SELECT state,evidence,at FROM receipts WHERE message_id=?',(message['message_id'],))
        result['presentation_confirmed']=message['state']=='presented' or bool(receipt and receipt['state']=='presented')
        result['receipt_at']=receipt['at'] if receipt else None
        result['receipt_state']=receipt['state'] if receipt else None
        result['reply_count']=self._row('SELECT COUNT(*) AS n FROM messages WHERE in_reply_to=?', (message['message_id'],))['n']
        result['reply_message_ids']=[row['message_id'] for row in self.db.execute(
            'SELECT message_id FROM messages WHERE in_reply_to=? ORDER BY created_at,message_id LIMIT 20',
            (message['message_id'],))]
        result['delivery_reason'] = _receipt_reason(receipt)
        if result['delivery_reason'] is not None:
            result['delivery_checked_at'] = receipt['at']
        endpoint=self._row('SELECT host_id,retired,last_heartbeat FROM endpoints WHERE endpoint_id=?',(message['recipient_endpoint'],))
        result['recipient_host_id']=endpoint['host_id'] if endpoint else None
        result['recipient_retired']=bool(endpoint['retired']) if endpoint else None
        result['recipient_online']=bool(endpoint and not endpoint['retired'] and self._now()-endpoint['last_heartbeat']<=30)
        return result

    def diagnostic_identity(self, req):
        """Read-only host-owned endpoint/native evidence for process continuity checks."""
        host = self._auth(req)
        active_only = req.get('active_only') is True
        ids = req.get('endpoint_ids')
        if ids is not None and (not isinstance(ids, list) or not 1 <= len(ids) <= 32
                                or any(not isinstance(x, str) or not x or len(x) > 128 for x in ids)):
            raise HubError('invalid_request', 'endpoint_ids requires 1 to 32 bounded endpoint IDs')
        active_filter = ' AND retired=0' if active_only else ''
        native_filter = ' AND e.retired=0' if active_only else ''
        args = (host,)
        if ids is not None:
            placeholders = ','.join('?' for _ in ids)
            active_filter += ' AND endpoint_id IN (' + placeholders + ')'
            native_filter += ' AND e.endpoint_id IN (' + placeholders + ')'
            args += tuple(ids)
        try:
            endpoints = [dict(row) for row in self.db.execute(
                'SELECT endpoint_id,participant_id,host_id,session,pane,pid,pid_start,runtime_id,platform,incarnation,last_heartbeat,retired '
                'FROM endpoints WHERE host_id=?' + active_filter + ' ORDER BY endpoint_id', args)]
            native = [dict(row) for row in self.db.execute(
                'SELECT n.endpoint_id,n.native_kind,n.native_id FROM endpoint_native n '
                'JOIN endpoints e ON e.endpoint_id=n.endpoint_id WHERE e.host_id=?' + native_filter + ' ORDER BY n.endpoint_id', args)]
            projects = [dict(row) for row in self.db.execute(
                'SELECT project_id,alias,host_id,path FROM projects WHERE host_id=? ORDER BY project_id', (host,))]
        except (OSError, sqlite3.Error) as exc:
            classified = resource_error(exc, 'outcome_query')
            if classified: raise classified from None
            raise HubError('unavailable', 'diagnostic identity unavailable') from None
        return {'host_id': host, 'endpoints': endpoints, 'endpoint_native': native, 'projects': projects}

    def messaging_capabilities(self, req):
        self._auth(req)
        return {'capabilities': ['native_attest', 'native_continuity',
                                'read_only_diagnose', 'diagnostic_identity', 'resource_exhausted', 'send_targets_v1',
                                'native_terminal_switch_v1', 'terminal_unwritten_release_v1',
                                'native_begin_present', 'native_pending', 'native_drain', 'native_handoff', recipient.CAPABILITY, 'recipient_native_continuity_v1', 'native_cc_v1'],
                'native_runtime': {'hub_version': HUB_NATIVE_VERSION}, 'peers': {}}

    def dispatch(self, req):
        op=req.get("op")
        if op in ('recipient_observe', 'recipient_list', 'recipient_resume', 'recipient_select', 'recipient_clear',
                  'recovery_grant', 'recovery_read', 'recovery_revoke', 'recovery_reply'):
            return recipient.dispatch(self, req)
        if op in ('messaging_capabilities', 'peer_messaging_capabilities'):
            return self.messaging_capabilities(req)
        if op == 'diagnostic_identity': return self.diagnostic_identity(req)
        if op == 'pane_health': return self.pane_health(req)
        if op == 'send_targets': return self.send_targets(req)
        if op == 'target_status': return self.target_status(req)
        if op == "task_capabilities":
            self._auth(req)
            from tasks import task_capabilities
            return {"capabilities": task_capabilities()}
        if op == "directory_update":
            self._auth(req)
            if "expected_revision" not in req:
                raise HubError("revision_conflict", "expected revision required")
            return self.directory_import(dict(req, admin_token=self.admin_token))
        if op=="ping": return {"maintenance":self._maintenance(),"revision":int(self._row("SELECT value FROM metadata WHERE key='directory_revision'")[0])}
        if op=="directory_import": return self.directory_import(req)
        if op=="directory_list": self._auth(req); return self.directory_list()
        if op=="directory_resolve": self._auth(req); p=self._participant(req["address"]); return dict(p)
        if op=="native_attest": return self.attest_native(req)
        if op=="native_terminal_switch": return self.switch_terminal_native(req)
        if op=="native_handoff": return self._handoff_native_delivery(req, dead_owner=req.get('dead_owner'))
        if op=="endpoint_register": return self.register(req)
        if op=="endpoint_discard_launcher":
            host = self._auth(req)
            self._tx()
            try:
                ep = self._host_endpoint(host, req['endpoint_id'])
                key = ep['endpoint_id']
                if (not ep['pane'] or ep['incarnation'] != req.get('incarnation')
                        or self._row('SELECT 1 FROM endpoint_native WHERE endpoint_id=?', (key,))
                        or self._row('SELECT 1 FROM messages WHERE sender_endpoint=? OR recipient_endpoint=?', (key, key))):
                    raise HubError('stale_session', 'launcher retirement requires an unused endpoint incarnation')
                self.db.execute('UPDATE endpoints SET retired=1 WHERE endpoint_id=?', (key,))
                self._commit()
                return {'retired': key}
            except Exception:
                self._rollback()
                raise
        if op=="endpoint_retire":
            host = self._auth(req)
            self._tx()
            try:
                ep = self._host_endpoint(host, req['endpoint_id'])
                preserve = (req.get('preserve_mailbox') is True and ep['platform'] == 'cdx'
                            and self._row('SELECT 1 FROM endpoint_native WHERE endpoint_id=?', (ep['endpoint_id'],)))
                self.db.execute('UPDATE endpoints SET retired=1 WHERE endpoint_id=?', (ep['endpoint_id'],))
                if not preserve:
                    self.db.execute("UPDATE messages SET state='stale_session' WHERE recipient_endpoint=? AND state IN ('accepted','queued','adapter_received')",
                                    (ep['endpoint_id'],))
                self._commit()
                return {'retired': ep['endpoint_id']}
            except Exception:
                self._rollback()
                raise
        if op == "endpoints_list":
            host = self._auth(req)
            sql = "SELECT * FROM endpoints WHERE host_id=?"
            if req.get("active_only") is True:
                sql += " AND retired=0"
            return {"endpoints": [dict(x) for x in self.db.execute(sql, (host,))]}
        if op=="directory_retire": return self.directory_retire(req)
        if op=="submit": return self._submit_redirected(req)
        if op=='receive_work': return self.receive_work(req)
        if op=='receive_finish': return self.receive_finish(req)
        if op=='submission_status': return self.submission_status(req)
        if op=='query_local': return Hub.dispatch(self,dict(req,op='query'))
        if op=='diagnose_local': return self.diagnose(dict(req,op='diagnose'))
        if op=="inbox": return self.inbox(req)
        if op=="inbox_notice": return self.inbox_notice(req)
        if op=="native_pending": return self.native_pending(req)
        if op=="native_drain": return self.native_pending(req, drain=True)
        if op=="claim": return self.claim(req)
        if op=="receipt": return self.receipt(req)
        if op=="begin_present": return self.begin_present(req)
        if op=="defer_unwritten_terminal": return self.defer_unwritten_terminal(req)
        if op=="native_begin_present": return self.begin_present(req, native=True)
        if op=="cancel": return self.cancel(req)
        if op=="delivery_status": return self.delivery_status(req)
        if op=="diagnose": return self.diagnose(req)
        if op=="outbox": return self.outbox(req)
        if op=="query":
            host=self._auth(req); m=self._row("SELECT * FROM messages WHERE message_id=?",(req.get("message_id"),));
            if not m: raise HubError("not_found","message not found")
            # Read expiry through delivery_summary; never mutate before or after
            # party authorization in a query (including rejected queries).
            ep=self._host_endpoint(host,req.get("endpoint_id"));
            if not any(self._same_native_party(ep, party) for party in (m["sender_endpoint"], m["recipient_endpoint"])): raise HubError("unauthorized","not party to message")
            # Same resolved sender the inbox and claim views carry: a reader that fetches
            # one message by ID must not have to trust the name written in its body.
            result = self.message_views([m], response_kind="query")[0]
            response = self.response_evidence(m)
            result.update(response)
            result['delivery_summary'] = self.delivery_summary(m, response)
            result["reader_is_recipient"] = self._same_native_party(ep, m["recipient_endpoint"])
            receipt = self._row("SELECT evidence,at FROM receipts WHERE message_id=?", (m["message_id"],))
            if receipt and m["state"] in ("accepted", "queued", "adapter_received", "uncertain"):
                reason = _receipt_reason(receipt)
                if reason: result.update(delivery_reason=reason, delivery_checked_at=receipt['at'])
            self._check_message_response(result)
            return result
        if op=="maintenance":
            self._auth(req,True); mode=req.get("mode");
            if mode not in ("stopped","probe","open"): raise HubError("invalid_maintenance","invalid mode")
            self.db.execute("UPDATE metadata SET value=? WHERE key='maintenance'",(mode,)); return {"maintenance":mode}
        raise HubError("unknown_op", "unknown operation")


def main(argv=None):
    ap=argparse.ArgumentParser(); ap.add_argument("--socket",required=True); ap.add_argument("--db",required=True); ap.add_argument("--config",required=True); args=ap.parse_args(argv)
    os.umask(0o077)
    Path(args.socket).parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    lock = open(args.socket+".lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try: os.unlink(args.socket)
    except FileNotFoundError: pass
    config = Hub._load_config(args.config)
    factory = Hub
    if config.get('host_id'):
        from federation import FederatedHub
        factory = FederatedHub
    s=socket.socket(socket.AF_UNIX); s.bind(args.socket); s.listen(16); os.chmod(args.socket,0o600)
    if factory is Hub:
        import threading
        def dispatch(req):
            ro = req.get('op') in ('diagnose', 'peer_diagnose', 'diagnostic_identity', 'messaging_capabilities', 'peer_messaging_capabilities', 'submission_status', 'query_local', 'diagnose_local', 'pane_health', 'send_targets', 'target_status', 'peer_target_directory')
            instance=factory(args.db,args.config, read_only=ro)
            try: return instance.dispatch(req)
            finally: instance.close()
        try: serve_socket(s,dispatch)
        finally: s.close()
    else:
        import threading
        def dispatch(req):
            ro = req.get('op') in ('diagnose', 'peer_diagnose', 'diagnostic_identity', 'messaging_capabilities', 'peer_messaging_capabilities', 'submission_status', 'query_local', 'diagnose_local', 'pane_health', 'send_targets', 'target_status', 'peer_target_directory')
            instance=factory(args.db,args.config, read_only=ro)
            try: return instance.dispatch(req)
            finally: instance.close()
        def retry_loop():
            while True:
                instance=None
                try:
                    instance=factory(args.db,args.config)
                    instance.tick()
                except (OSError, HubError, sqlite3.Error): pass
                finally:
                    if instance: instance.close()
                time.sleep(2)
        threading.Thread(target=retry_loop,daemon=True).start()
        try: serve_socket(s,dispatch,concurrent=True)
        finally: s.close()

if __name__ == "__main__": main()
