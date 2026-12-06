import importlib.util
import json
import os
import subprocess
import shutil
import time
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "unified" / "identity.py"
spec = importlib.util.spec_from_file_location("unified_identity", SOURCE)
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)


class TmuxSocketRecoveryTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('tmux'), 'tmux required')
    def test_unlinked_socket_restores_same_live_server_and_rejects_pid_reuse(self):
        with tempfile.TemporaryDirectory() as raw:
            env = dict(os.environ, TMUX_TMPDIR=raw)
            env.pop('TMUX', None)
            with patch.dict(os.environ, env, clear=True), patch.object(identity, '_TMUX_SERVER', None), patch.object(identity, '_TMUX_RECOVERY_AT', 0):
                subprocess.run(['tmux', '-f', '/dev/null', 'new-session', '-d', '-s', 'recovery-test', 'sleep 60'], check=True)
                try:
                    observation = Path(raw) / 'server-observation'
                    rows = identity._tmux_rows(observation)
                    before = (identity._TMUX_SERVER, rows[0]['pane_pid'])
                    socket_path = Path(before[0][2])
                    socket_path.unlink()
                    live = identity._process_info(before[0][0])
                    with patch.object(identity, '_TMUX_SERVER', None):
                        with patch.object(identity, '_process_info', return_value=dict(live, pid_start='reused')), patch.object(identity.os, 'kill') as kill:
                            self.assertFalse(identity._recover_tmux_socket(observation))
                            kill.assert_not_called()
                        after = identity._tmux_rows(observation)
                        self.assertEqual((identity._TMUX_SERVER, after[0]['pane_pid']), before)
                finally:
                    subprocess.run(['tmux', 'kill-server'], capture_output=True)


class UnifiedIdentityTest(unittest.TestCase):
    def test_native_storage_reports_service_permission_without_paths_or_identity(self):
        with patch.object(identity.Path, 'stat', side_effect=PermissionError('private path')):
            self.assertEqual(identity.native_storage_status(),
                             {'catalog': 'permission_denied', 'sessions': 'permission_denied'})

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.project = root / "project"
        self.project.mkdir()
        self.registry = root / "registry"
        self.registry.mkdir()
        self.projects = [{"project_id": "demo", "alias": "demo", "host_id": "host-a",
                          "path": str(self.project)}]
        self.record = {"alias": "demo.cc", "project": str(self.project), "pid": 101,
                       "pid_start": 77, "observed_at": 100, "session_id": "sess",
                       "runtime_id": "runtime-1", "pane": "%1"}
        (self.registry / "demo.cc.json").write_text(json.dumps(self.record))

    def live(self, pid):
        return {101: {"ppid": 1, "pid_start": 77, "uid": 501,
                      "command": "claude --session sess"}}[pid]

    def test_discovery_and_stable_incarnation(self):
        one = identity.discover_endpoints(self.registry, "host-a", self.projects,
                                          now=100, inspect_process=self.live)
        two = identity.discover_endpoints(self.registry, "host-a", self.projects,
                                          now=100, inspect_process=self.live)
        self.assertEqual(one, two)
        self.assertEqual(one[0]["participant_id"], "demo:cc")
        self.assertEqual(one[0]["address"], "demo.cc")
        self.assertEqual(one[0]["endpoint_id"], identity.discover_endpoints(
            self.registry, "host-a", self.projects, now=100, inspect_process=self.live)[0]["endpoint_id"])

    def test_cross_project_native_registry_does_not_poison_fallback(self):
        native = '11111111-1111-4111-8111-111111111111'
        record = dict(self.record, alias='demo.cdx', session='shared', session_id=native)
        (self.registry / 'demo.cc.json').unlink()
        (self.registry / 'demo.cdx.json').write_text(json.dumps(record))
        process = lambda pid: dict(ppid=1, pid_start=77, uid=os.getuid(), command='codex app-server --stdio')
        metadata = [dict(thread_id=native, cwd=str(self.project / 'unrelated'), source_kind='cli')]
        with patch.object(identity, 'native_thread_metadata', return_value=metadata):
            rejected = identity.discover_endpoints(self.registry, 'host-a', self.projects, now=100, inspect_process=process)
        self.assertEqual(rejected, [])
        pane = dict(role='codex-p1', pane_pid='101', alias='demo', project=str(self.project), session='shared', pane='%1')
        found = identity.discover_tmux_endpoints('host-a', self.projects, rejected, panes=lambda: [pane], descendants=lambda pid: [], inspect_process=process)
        context = dict(thread_id='current-native', session_id='current-native', platform='cdx')
        adopted = identity.adopt_native_conversation(found, context, [dict(thread_id='current-native', cwd=str(self.project), source_kind='cli')])
        self.assertEqual(adopted[0]['thread_id'], 'current-native')
        metadata[0]['cwd'] = str(self.project)
        with patch.object(identity, 'native_thread_metadata', return_value=metadata):
            preserved = identity.discover_endpoints(self.registry, 'host-a', self.projects, now=100, inspect_process=process)
        self.assertEqual(preserved[0]['session_id'], native)
        # A real same-project competing thread remains fenced, not overwritten.
        self.assertEqual(identity.adopt_native_conversation(preserved, context, [dict(thread_id='current-native', cwd=str(self.project))])[0]['session_id'], native)

    def test_stale_and_pid_reuse_and_proxy_are_rejected(self):
        self.assertEqual(identity.discover_endpoints(self.registry, "host-a", self.projects,
                                                     now=100 + 172801, inspect_process=self.live), [])
        self.record["observed_at"] = 100
        self.record["pid_start"] = 78
        (self.registry / "demo.cc.json").write_text(json.dumps(self.record))
        self.assertEqual(identity.discover_endpoints(self.registry, "host-a", self.projects,
                                                     now=100, inspect_process=self.live), [])
        self.record["pid_start"] = 77
        (self.registry / "demo.cc.json").write_text(json.dumps(self.record))
        self.assertEqual(identity.discover_endpoints(self.registry, "host-a", self.projects,
                                                     now=100, inspect_process=lambda _: {
                                                         "ppid": 1, "pid_start": 77, "uid": 501,
                                                         "command": "ssh proxy"}), [])

    def test_binding_requires_ancestry_and_rejects_ambiguity(self):
        endpoint = identity.discover_endpoints(self.registry, "host-a", self.projects,
                                               now=100, inspect_process=self.live)[0]
        def child(pid):
            if pid == 9:
                return {"ppid": 101, "pid_start": 66, "uid": 501, "command": "host-agent"}
            return self.live(pid)
        self.assertEqual(identity.bind_caller(9, 501, [endpoint], inspect_process=child), endpoint)
        with self.assertRaises(identity.IdentityError):
            identity.bind_caller(9, 501, [endpoint], claimed_alias="other.cc", inspect_process=child)
        other = dict(endpoint, endpoint_id="other", address="demo.cc", pid=101, pid_start=77)
        with self.assertRaisesRegex(identity.IdentityError, "ambiguous"):
            identity.bind_caller(9, 501, [endpoint, other], inspect_process=child)

    def test_shared_app_server_cannot_bind_itself_children_or_launcher(self):
        launcher = {"endpoint_id": "launcher", "address": "demo.cdx", "platform": "cdx",
                    "pid": 101, "pid_start": 77, "session": "sess"}
        daemon = dict(launcher, endpoint_id="daemon", pid=102, pid_start=88)
        child = dict(launcher, endpoint_id="child", pid=103, pid_start=99)
        processes = {
            101: {"ppid": 1, "pid_start": 77, "uid": 501, "command": "codex resume --last"},
            102: {"ppid": 101, "pid_start": 88, "uid": 501, "command": ""},
            103: {"ppid": 102, "pid_start": 99, "uid": 501, "command": "codex tool-child"},
        }
        for command in ("codex app-server --listen unix:// --managed-daemon",
                        "/opt/bin/codex app-server",
                        "/opt/bin/node /opt/lib/codex.js app-server"):
            processes[102]["command"] = command
            for caller in (102, 103):
                for endpoint in (launcher, daemon, child):
                    for alias in (None, "demo.cdx"):
                        with self.subTest(command=command, caller=caller,
                                          endpoint=endpoint["endpoint_id"], alias=alias):
                            with self.assertRaisesRegex(identity.IdentityError, "app-server ancestry"):
                                identity.bind_caller(caller, 501, [endpoint], session="sess",
                                                     claimed_alias=alias,
                                                     inspect_process=processes.__getitem__)

    def test_standalone_codex_cli_child_still_binds(self):
        endpoint = {"endpoint_id": "cli", "address": "demo.cdx", "platform": "cdx",
                    "pid": 101, "pid_start": 77, "session": "sess"}
        processes = {
            101: {"ppid": 1, "pid_start": 77, "uid": 501, "command": "codex resume --last"},
            102: {"ppid": 101, "pid_start": 88, "uid": 501, "command": "tproj-msg"},
        }
        for command in ("tproj-msg", 'tproj-msg peer "codex app-server"',
                        "zsh -c 'tproj-msg peer \"codex app-server\"'"):
            processes[102]["command"] = command
            with self.subTest(command=command):
                self.assertEqual(identity.bind_caller(102, 501, [endpoint], session="sess",
                                                      claimed_alias="demo.cdx",
                                                      inspect_process=processes.__getitem__), endpoint)

    def test_shared_app_server_binds_native_conversation_and_rejects_cross_project(self):
        base = {"address": "demo.cdx", "platform": "cdx", "session": "shared",
                "pid": 101, "pid_start": 77}
        first = dict(base, endpoint_id="one", participant_id="demo:cdx", project_id="demo",
                     thread_id="thread-one", session_id="session-one")
        second = dict(base, endpoint_id="two", participant_id="other:cdx", project_id="other",
                      address="other.cdx", thread_id="thread-two", session_id="session-two")
        processes = {
            101: {"ppid": 1, "pid_start": 77, "uid": 501, "command": "codex app-server --stdio"},
            102: {"ppid": 101, "pid_start": 88, "uid": 501, "command": "tproj-msg"},
        }
        context = {"thread_id": "thread-one", "session_id": "session-one", "project_id": "demo", "platform": "cdx"}
        self.assertEqual(identity.bind_caller(102, 501, [first, second], session="shared",
                                              claimed_alias="demo.cdx", conversation=context,
                                              inspect_process=processes.__getitem__), first)
        with self.assertRaises(identity.IdentityError):
            identity.bind_caller(102, 501, [first, second], session="shared",
                                 claimed_alias="other.cdx", conversation=context,
                                 inspect_process=processes.__getitem__)

    def test_shared_daemon_adopts_unrelated_tool_process_by_native_id(self):
        endpoint = {"endpoint_id": "adopt", "participant_id": "demo:cdx", "project_id": "demo",
                    "address": "demo.cdx", "platform": "cdx", "session": "shared",
                    "pid": 101, "pid_start": 77, "thread_id": "thread-adopt", "session_id": "session-adopt"}
        processes = {
            101: {"ppid": 1, "pid_start": 77, "uid": 501, "command": "codex app-server --stdio"},
            201: {"ppid": 1, "pid_start": 88, "uid": 501, "command": "codex app-server --stdio"},
            202: {"ppid": 201, "pid_start": 99, "uid": 501, "command": "tproj-msg"},
        }
        self.assertEqual(identity.bind_caller(202, 501, [endpoint], conversation={"thread_id": "thread-adopt"},
                                              inspect_process=processes.__getitem__), endpoint)

    def test_native_context_accepts_one_id_but_rejects_empty(self):
        self.assertEqual(identity.native_conversation_context({"CODEX_THREAD_ID": "t"}), {"thread_id": "t", "platform": "cdx"})
        self.assertEqual(identity.native_conversation_context({"CODEX_SESSION_ID": "s"}), {"session_id": "s", "platform": "cdx"})
        self.assertEqual(identity.native_conversation_context({}), {})

    def test_native_catalog_adopts_unique_tmux_endpoint_without_replacing_id(self):
        endpoint = {"endpoint_id": "stable", "platform": "cdx", "project_path": str(self.project),
                    "runtime_id": "tmux:sess:%1:77"}
        adopted = identity.adopt_native_conversation(
            [endpoint], {"thread_id": "thread-native", "session_id": "thread-native"},
            [{"host_id": "local", "thread_id": "thread-native", "cwd": str(self.project)}])
        self.assertEqual(adopted[0]["endpoint_id"], "stable")
        self.assertEqual(adopted[0]["thread_id"], "thread-native")
        self.assertEqual(adopted[0]["session_id"], "thread-native")

    def test_native_adoption_scopes_codex_and_preserves_conflicting_binding(self):
        cdx = {"endpoint_id": "cdx", "platform": "cdx", "project_path": str(self.project),
               "runtime_id": "tmux:cdx"}
        cc = {"endpoint_id": "cc", "platform": "cc", "project_path": str(self.project),
              "runtime_id": "tmux:cc"}
        adopted = identity.adopt_native_conversation(
            [cdx, cc], {"thread_id": "thread-native", "session_id": "thread-native"},
            [{"host_id": "local", "thread_id": "thread-native", "cwd": str(self.project)}])
        self.assertEqual(adopted[0]["thread_id"], "thread-native")
        self.assertNotIn("thread_id", adopted[1])
        bound = dict(cdx, thread_id="other-thread", session_id="other-session")
        preserved = identity.adopt_native_conversation(
            [bound], {"thread_id": "thread-native", "session_id": "session-native"},
            [{"host_id": "local", "thread_id": "thread-native", "cwd": str(self.project)}])
        self.assertEqual(preserved[0]["thread_id"], "other-thread")

    def test_composed_adoption_binds_shared_daemon_tmux_endpoint(self):
        cdx = {"endpoint_id": "tmux-cdx", "participant_id": "demo:cdx", "platform": "cdx",
               "project_path": str(self.project), "session": "tproj", "runtime_id": "tmux:tproj:%3:77",
               "pid": 101, "pid_start": 77}
        cc = dict(cdx, endpoint_id="tmux-cc", participant_id="demo:cc", platform="cc", pid=111, pid_start=88)
        context = {"thread_id": "native-equal", "session_id": "native-equal", "platform": "cdx"}
        adopted = identity.adopt_native_conversation([cdx, cc], context,
                    [{"host_id": "local", "thread_id": "native-equal", "cwd": str(self.project)}])
        processes = {
            101: {"ppid": 1, "pid_start": 77, "uid": 501, "command": "codex"},
            201: {"ppid": 1, "pid_start": 99, "uid": 501, "command": "codex app-server --stdio"},
            202: {"ppid": 201, "pid_start": 100, "uid": 501, "command": "tproj-msg"},
        }
        bound = identity.bind_caller(202, 501, adopted, conversation=context,
                                     inspect_process=processes.__getitem__)
        self.assertEqual(bound["endpoint_id"], "tmux-cdx")

    def test_native_catalog_keeps_long_lived_cli_thread(self):
        db = Path(self.tmp.name) / "codex.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE local_thread_catalog(host_id TEXT, thread_id TEXT, cwd TEXT, source_kind TEXT, source_updated_at REAL)")
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)", ("local", "old", str(self.project), "cli", 1.0))
        self.assertEqual(identity.native_thread_metadata("old", db)[0]["thread_id"], "old")

    def test_native_catalog_closes_readonly_connection_on_success_and_error(self):
        db = Path(self.tmp.name) / "tracked.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE local_thread_catalog(host_id TEXT, thread_id TEXT, cwd TEXT, source_kind TEXT, source_updated_at REAL)")
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)", ("local", "tracked", str(self.project), "cli", 1.0))

        opened = []

        class TrackingConnection:
            def __init__(self, inner, fail=False):
                self.inner = inner
                self.fail = fail
                self.closed = False

            @property
            def row_factory(self):
                return self.inner.row_factory

            @row_factory.setter
            def row_factory(self, value):
                self.inner.row_factory = value

            def execute(self, *args):
                if self.fail:
                    raise sqlite3.OperationalError("injected read failure")
                return self.inner.execute(*args)

            def close(self):
                self.closed = True
                self.inner.close()

        def connect(target, **kwargs):
            wrapper = TrackingConnection(sqlite3.connect(target, **kwargs), fail=bool(opened))
            opened.append(wrapper)
            return wrapper

        self.assertEqual(identity.native_thread_metadata("tracked", db, connect=connect)[0]["thread_id"], "tracked")
        self.assertTrue(opened[0].closed)
        self.assertEqual(identity.native_thread_metadata("tracked", db, connect=connect), [])
        self.assertTrue(opened[1].closed)

    def test_native_rollout_adopts_and_binds_when_catalog_is_missing(self):
        thread = "019e9e25-a537-75c3-821e-8d057e86d19e"
        sessions = Path(self.tmp.name) / "sessions" / "2026" / "10" / "02"
        sessions.mkdir(parents=True)
        rollout = sessions / f"rollout-2026-10-02T22-31-44-{thread}.jsonl"
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": thread, "cwd": str(self.project),
            "originator": "codex-tui", "source": "vscode"}}) + "\n")
        metadata = identity.native_thread_metadata(thread, db_path=Path(self.tmp.name) / "missing.db",
                                                  sessions_root=Path(self.tmp.name) / "sessions")
        endpoint = {"endpoint_id": "tmux", "participant_id": "demo:cdx", "project_id": "demo",
                    "platform": "cdx", "project_path": str(self.project), "session": "shared",
                    "pid": 101, "pid_start": 77}
        context = {"thread_id": thread, "session_id": thread, "platform": "cdx"}
        adopted = identity.adopt_native_conversation([endpoint], context, metadata)
        self.assertEqual(adopted[0]["thread_id"], thread)
        processes = {
            101: {"ppid": 1, "pid_start": 77, "uid": 501, "command": "codex app-server --stdio"},
            102: {"ppid": 101, "pid_start": 88, "uid": 501, "command": "tproj-msg"},
        }
        self.assertEqual(identity.bind_caller(102, 501, adopted, conversation=context,
                                              inspect_process=processes.__getitem__), adopted[0])

    def test_native_vscode_catalog_transition_requires_matching_rollout_and_binds(self):
        thread = "019e9e25-a537-75c3-821e-8d057e86d19e"
        sessions = Path(self.tmp.name) / "sessions" / "2026" / "10" / "02"
        sessions.mkdir(parents=True)
        (sessions / f"rollout-2026-10-02T22-31-44-{thread}.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {
                "id": thread, "session_id": thread, "cwd": str(self.project),
                "originator": "codex-tui", "source": "vscode"}}) + "\n")
        db = Path(self.tmp.name) / "codex.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE local_thread_catalog(host_id TEXT, thread_id TEXT, cwd TEXT, source_kind TEXT, source_updated_at REAL)")
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)",
                         ("local", thread, str(self.project), "vscode", 1.0))
        metadata = identity.native_thread_metadata(thread, db, Path(self.tmp.name) / "sessions")
        self.assertEqual(metadata[0]["source_kind"], "vscode-rollout")
        endpoint = {"endpoint_id": "tmux", "participant_id": "demo:cdx", "project_id": "demo",
                    "platform": "cdx", "project_path": str(self.project), "session": "shared",
                    "pid": 101, "pid_start": 77}
        context = {"thread_id": thread, "session_id": thread, "platform": "cdx"}
        adopted = identity.adopt_native_conversation([endpoint], context, metadata)
        processes = {
            101: {"ppid": 1, "pid_start": 77, "uid": 501, "command": "codex app-server --stdio"},
            102: {"ppid": 101, "pid_start": 88, "uid": 501, "command": "tproj-msg"},
        }
        self.assertEqual(identity.bind_caller(102, 501, adopted, conversation=context,
                                              inspect_process=processes.__getitem__), adopted[0])

    def test_native_vscode_catalog_transition_rejects_conflicts(self):
        thread = "019e9e25-a537-75c3-821e-8d057e86d19e"
        sessions = Path(self.tmp.name) / "sessions" / "2026" / "10" / "02"
        sessions.mkdir(parents=True)
        (sessions / f"rollout-2026-10-02T22-31-44-{thread}.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {
                "id": thread, "session_id": thread, "cwd": str(self.project),
                "originator": "codex-tui", "source": "vscode"}}) + "\n")
        db = Path(self.tmp.name) / "codex.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE local_thread_catalog(host_id TEXT, thread_id TEXT, cwd TEXT, source_kind TEXT, source_updated_at REAL)")
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)",
                         ("local", thread, str(self.project / "elsewhere"), "vscode", 1.0))
        self.assertEqual(identity.native_thread_metadata(thread, db, Path(self.tmp.name) / "sessions"), [])
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM local_thread_catalog")
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)",
                         ("local", thread, str(self.project), "vscode", 1.0))
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)",
                         ("local", thread, str(self.project), "vscode", 2.0))
        self.assertEqual(identity.native_thread_metadata(thread, db, Path(self.tmp.name) / "sessions"), [])
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM local_thread_catalog")
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)",
                         ("local", thread, str(self.project), "vscode", 1.0))
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)",
                         ("local", thread, str(self.project), "other", 2.0))
        self.assertEqual(identity.native_thread_metadata(thread, db, Path(self.tmp.name) / "sessions"), [])
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM local_thread_catalog")
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)",
                         ("local", thread, str(self.project), "vscode", 1.0))
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)",
                         ("remote", thread, str(self.project), "vscode", 2.0))
        self.assertEqual(identity.native_thread_metadata(thread, db, Path(self.tmp.name) / "sessions"), [])

    def test_native_rollout_rejects_wrong_source_and_conflicting_catalog(self):
        thread = "019e9e25-a537-75c3-821e-8d057e86d19e"
        sessions = Path(self.tmp.name) / "sessions" / "2026" / "10" / "02"
        sessions.mkdir(parents=True)
        rollout = sessions / f"rollout-2026-10-02T22-31-44-{thread}.jsonl"
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": thread, "session_id": thread, "cwd": str(self.project),
            "originator": "other-client", "source": "vscode"}}) + "\n")
        self.assertEqual(identity.native_thread_metadata(thread, db_path=Path(self.tmp.name) / "missing.db",
                                                         sessions_root=Path(self.tmp.name) / "sessions"), [])
        endpoint = {"endpoint_id": "tmux", "platform": "cdx", "project_path": str(self.project)}
        conflicting = [{"host_id": "local", "thread_id": thread, "session_id": "other-session",
                        "cwd": str(self.project), "source_kind": "cli"}]
        self.assertEqual(identity.adopt_native_conversation(
            [endpoint], {"thread_id": thread, "session_id": "requested-session"}, conflicting), [endpoint])

    def test_native_catalog_conflict_blocks_rollout_fallback(self):
        thread = "019e9e25-a537-75c3-821e-8d057e86d19e"
        sessions = Path(self.tmp.name) / "sessions" / "2026" / "10" / "02"
        sessions.mkdir(parents=True)
        (sessions / f"rollout-2026-10-02T22-31-44-{thread}.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {
                "id": thread, "cwd": str(self.project), "originator": "codex-tui", "source": "vscode"}})
            + "\n")
        db = Path(self.tmp.name) / "codex.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE local_thread_catalog(host_id TEXT, thread_id TEXT, cwd TEXT, source_kind TEXT, source_updated_at REAL)")
            conn.execute("INSERT INTO local_thread_catalog VALUES(?,?,?,?,?)",
                         ("remote", thread, str(self.project), "cli", 1.0))
        self.assertEqual(identity.native_thread_metadata(thread, db, Path(self.tmp.name) / "sessions"), [])

    def test_managed_server_does_not_hide_live_terminal_receiver(self):
        pane = {"role": "codex-p1", "pane_pid": "10", "alias": "demo",
                "current_path": str(self.project), "session": "sess", "pane": "%1"}
        server = {'participant_id':'p:cdx', 'platform':'cdx', 'pane':None}
        inspect = lambda pid: dict(ppid=1, pid_start=77, uid=os.getuid(), command='codex')
        found = identity.discover_tmux_endpoints('host-a', self.projects, [server],
            panes=lambda: [pane], descendants=lambda pid: [], inspect_process=inspect)
        self.assertEqual([e['pane'] for e in found], ['%1'])

    def test_tmux_direct_agent_root_survives_expired_registry(self):
        pane = {"role": "claude-p1", "pane_pid": "10", "alias": "demo",
                "current_path": str(self.project), "session": "sess", "pane": "%1"}
        def inspect(pid):
            return {"ppid": 1, "pid_start": 77, "uid": os.getuid(),
                    "command": "claude" if pid == 10 else "sh"}
        found = identity.discover_tmux_endpoints("host-a", self.projects,
                    panes=lambda: [pane], descendants=lambda pid: [], inspect_process=inspect)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["pid"], 10)
        pane["pane_pid"] = "20"
        self.assertEqual(identity.discover_tmux_endpoints("host-a", self.projects,
                    panes=lambda: [pane], descendants=lambda pid: [], inspect_process=inspect), [])

    def test_tmux_shell_command_mentioning_codex_is_not_an_agent(self):
        pane = {"role": "codex-p1", "pane_pid": "10", "alias": "demo",
                "current_path": str(self.project), "session": "sess", "pane": "%1"}
        processes = {
            10: dict(ppid=1, pid_start=77, uid=os.getuid(), command='sh -c /usr/local/bin/codex resume --last || exec /usr/local/bin/codex'),
            11: dict(ppid=10, pid_start=78, uid=os.getuid(), command='/usr/local/bin/codex resume --last'),
        }
        self.assertEqual(identity.discover_tmux_endpoints('host-a', self.projects,
            panes=lambda: [pane], descendants=lambda pid: [], inspect_process=processes.__getitem__), [])
        found = identity.discover_tmux_endpoints('host-a', self.projects,
            panes=lambda: [pane], descendants=lambda pid: [11], inspect_process=processes.__getitem__)
        self.assertEqual([item['pid'] for item in found], [11])
        processes[10]['command'] = 'python3 /usr/local/bin/tproj-cli-update @openai/codex'
        self.assertEqual(identity.discover_tmux_endpoints('host-a', self.projects,
            panes=lambda: [pane], descendants=lambda pid: [], inspect_process=processes.__getitem__), [])

    def test_tmux_fallback_requires_live_agent_descendant_and_deduplicates_registry(self):
        panes = lambda: [
            {"session": "sess", "pane": "%1", "pane_pid": "10", "project": str(self.project),
             "alias": "demo", "role": "claude-p1"},
            {"session": "sess", "pane": "%2", "pane_pid": "20", "project": str(self.project),
             "alias": "demo", "role": "codex-p1"},
            {"session": "sess", "pane": "%3", "pane_pid": "30", "project": str(self.project),
             "alias": "demo", "role": "claude-p2"},
        ]
        descendants = lambda pid: {10: [11], 20: [21], 30: [31]}[pid]
        processes = {
            11: {"ppid": 10, "pid_start": 111, "uid": os.getuid(), "command": "claude --session sess"},
            21: {"ppid": 20, "pid_start": 222, "uid": os.getuid(), "command": "ssh host codex"},
            31: {"ppid": 30, "pid_start": 333, "uid": os.getuid(), "command": "tmux helper"},
        }
        found = identity.discover_tmux_endpoints("host-a", self.projects, panes=panes,
                                                  descendants=descendants,
                                                  inspect_process=processes.__getitem__)
        self.assertEqual([item["participant_id"] for item in found], ["demo:cc"])
        again = identity.discover_tmux_endpoints("host-a", self.projects, found, panes=panes,
                                                  descendants=descendants,
                                                  inspect_process=processes.__getitem__)
        self.assertEqual(again, [])

    def test_tmux_fallback_preserves_distinct_live_panes_for_ambiguity_rejection(self):
        panes = lambda: [
            {"session": "sess", "pane": "%1", "pane_pid": "10", "project": str(self.project),
             "alias": "demo", "role": "claude-p1"},
            {"session": "sess", "pane": "%2", "pane_pid": "20", "project": str(self.project),
             "alias": "demo", "role": "claude-p2"},
        ]
        descendants = lambda pid: {10: [11], 20: [21]}[pid]
        processes = {
            11: {"ppid": 10, "pid_start": 111, "uid": os.getuid(), "command": "claude --session sess"},
            21: {"ppid": 20, "pid_start": 222, "uid": os.getuid(), "command": "claude --session sess"},
        }
        found = identity.discover_tmux_endpoints("host-a", self.projects, panes=panes,
                                                  descendants=descendants,
                                                  inspect_process=processes.__getitem__)
        self.assertEqual(len(found), 2)
        self.assertEqual({item["pane"] for item in found}, {"%1", "%2"})

    def test_fallback_to_registry_preserves_identity_only_for_verified_live_family(self):
        fallback = {"endpoint_id": "fallback", "participant_id": "demo:cdx", "host_id": "host-a",
                    "session": "sess", "pane": "%1", "pid": 101, "pid_start": 77,
                    "runtime_id": "tmux:sess:%1:77", "platform": "cdx"}
        registry = dict(fallback, endpoint_id="registry", pid=102, pid_start=88,
                        runtime_id="conversation-uuid")
        processes = {
            101: {"ppid": 1, "pid_start": 77, "uid": 501, "command": "node codex"},
            102: {"ppid": 101, "pid_start": 88, "uid": 501, "command": "codex"},
        }
        inspect = processes.__getitem__
        self.assertTrue(identity.same_live_process_family(fallback, registry, inspect_process=inspect))
        # A reused PID/start or changed process tree must never inherit identity.
        restarted = dict(registry, pid_start=99)
        self.assertFalse(identity.same_live_process_family(fallback, restarted, inspect_process=inspect))
        unrelated = dict(registry, pid=103, pid_start=90)
        processes[103] = {"ppid": 1, "pid_start": 90, "uid": 501, "command": "codex"}
        self.assertFalse(identity.same_live_process_family(fallback, unrelated, inspect_process=inspect))
        processes[101]['command'] = 'sh -c codex resume --last'
        self.assertFalse(identity.same_live_process_family(fallback, registry, inspect_process=inspect))

    def test_tmux_endpoint_id_differs_for_processes_started_in_the_same_second(self):
        # A Codex launcher wrapper and its agent child share a one-second
        # pid_start. Whichever one discovery binds must not reuse the other's
        # immutable endpoint ID (that collision stopped every host heartbeat).
        pane = {"role": "codex-p1", "project": str(self.project), "session": "tproj",
                "pane": "%3", "pane_pid": 10}
        def discover(pid):
            procs = {10: {"ppid": 1, "pid_start": 50, "uid": os.getuid(), "command": "zsh"},
                     pid: {"ppid": 10, "pid_start": 77, "uid": os.getuid(), "command": "codex resume --last"}}
            return identity.discover_tmux_endpoints(
                "host-a", self.projects, panes=lambda: [pane],
                descendants=lambda root: [pid], inspect_process=lambda p: procs[p])[0]
        wrapper, child = discover(201), discover(202)
        self.assertEqual(wrapper["pid_start"], child["pid_start"])
        self.assertNotEqual(wrapper["endpoint_id"], child["endpoint_id"])
        self.assertEqual(wrapper["runtime_id"], "tmux:tproj:%3:77")


if __name__ == "__main__":
    unittest.main()
