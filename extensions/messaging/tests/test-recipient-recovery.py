#!/usr/bin/env python3
"""Explicit routing must not turn a live daemon or alias into message authority."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from extensions.messaging.unified.hub import Hub, HubError
from extensions.messaging.unified.identity import observe_tui_native, IdentityError
from extensions.messaging.unified.tui_binding import Binding, launch, managed_args

NATIVE = '00000000-0000-4000-8000-000000000001'
OTHER = '00000000-0000-4000-8000-000000000002'


class SharedTuiBindingTest(unittest.TestCase):
    def test_stock_permission_flags_are_removed_only_for_equivalent_daemon_policy(self):
        from unittest.mock import Mock

        args = ['resume', '-s', 'danger-full-access', '-a', 'never', '--search']
        policy = {'sandbox_mode': 'danger-full-access', 'approval_policy': 'never'}
        for config in (policy, dict(policy, sandbox_mode='read-only'),
                       dict(policy, default_permissions='profile'), {}):
            with self.subTest(config=config):
                socket = Mock()
                socket.recv.side_effect = [json.dumps({'id': 1, 'result': {}}),
                                          json.dumps({'id': 2, 'result': {'config': config}})]
                if config == policy:
                    self.assertEqual(managed_args(args, socket), ['resume', '--search'])
                    calls = [json.loads(call.args[0]) for call in socket.send.call_args_list]
                    self.assertEqual([call['method'] for call in calls], ['initialize', 'initialized', 'config/read'])
                    self.assertEqual(calls[-1]['params']['cwd'], str(Path.cwd().resolve()))
                else:
                    with self.assertRaises(ValueError):
                        managed_args(args, socket)
                self.assertEqual(args[1:5], ['-s', 'danger-full-access', '-a', 'never'])
        socket = Mock()
        with self.assertRaises(ValueError):
            managed_args(args + ['--config', 'sandbox_mode="read-only"'], socket)
        self.assertEqual(managed_args(['resume', '--last'], socket), ['resume', '--last'])
        socket.send.assert_not_called()

    def test_stock_launch_reopens_verified_thread_else_picker_even_without_daemon(self):
        from unittest.mock import patch

        module = 'extensions.messaging.unified.tui_binding'
        with patch(module + '.subprocess.check_output', side_effect=OSError), \
                patch(module + '.os.execvp') as execute:
            with patch(module + '.verified_thread', return_value=None):
                launch(['codex', 'resume', '--last'])
                execute.assert_called_once_with('codex', ['codex', 'resume'])
            execute.reset_mock()
            with patch(module + '.verified_thread', return_value=NATIVE) as lookup:
                launch(['codex', 'resume', '--last', '-s', 'danger-full-access', '-a', 'never', '--search'])
                execute.assert_called_once_with('codex', ['codex', 'resume', NATIVE, '-s', 'danger-full-access',
                                                          '-a', 'never', '--search'])
                execute.reset_mock()
                launch(['codex', 'resume', OTHER])
                execute.assert_called_once_with('codex', ['codex', 'resume', OTHER])
                lookup.assert_called_once()

    def test_only_transient_probes_retry_and_fallback_warns_once(self):
        from unittest.mock import patch
        from io import StringIO
        m = 'extensions.messaging.unified.tui_binding'
        with patch(m + '.subprocess.check_output', side_effect=[TimeoutError(), TimeoutError(), b'{}']) as probe, \
                patch(m + '.time.sleep'), patch(m + '.os.execvp') as execute, patch('sys.stderr', new_callable=StringIO) as output:
            launch(['codex', 'resume', OTHER])
            self.assertEqual(probe.call_count, 3)
            self.assertEqual(output.getvalue().count('version_probe'), 1)
            self.assertNotIn(OTHER, output.getvalue())
            execute.assert_called_once_with('codex', ['codex','resume',OTHER])

    def test_explicit_thread_keeps_daemon_policy_rewrite(self):
        from unittest.mock import Mock

        socket = Mock()
        socket.recv.side_effect = [json.dumps({'id': 1, 'result': {}}), json.dumps({'id': 2, 'result': {'config': {
            'sandbox_mode': 'danger-full-access', 'approval_policy': 'never'}}})]
        args = ['resume', NATIVE, '-s', 'danger-full-access', '-a', 'never', '--search']
        self.assertEqual(managed_args(args, socket), ['resume', NATIVE, '--search'])

    def test_structured_background_open_and_unsubscribe_preserve_foreground(self):
        binding = Binding()
        original = {'id': NATIVE, 'cwd': '/project', 'ephemeral': False}
        temporary = {'id': OTHER, 'cwd': '/project', 'ephemeral': True}
        request = {'method': 'thread/start', 'id': 'temporary-structured-' + OTHER,
                   'params': {'ephemeral': True}}
        binding.request({'id': 1, 'method': 'thread/resume'})
        binding.response({'id': 1, 'result': {'thread': original}})
        binding.request(request)
        self.assertIsNone(binding.current)
        binding.response({'id': request['id'], 'result': {'thread': temporary}})
        binding.request({'id': 2, 'method': 'thread/unsubscribe', 'params': {'threadId': OTHER}})
        self.assertEqual(binding.current['thread_id'], NATIVE)

        binding.request(request)
        binding.response({'id': request['id'], 'result': {'thread': dict(temporary, ephemeral=False)}})
        self.assertIsNone(binding.current)
        # A genuine conversation open still changes the binding.
        binding.request({'id': 3, 'method': 'thread/start', 'params': {'ephemeral': False}})
        binding.response({'id': 3, 'result': {'thread': dict(temporary, ephemeral=False)}})
        self.assertEqual(binding.current['thread_id'], OTHER)

    def test_only_current_successful_thread_open_establishes_binding(self):
        binding = Binding()
        original = {'id': NATIVE, 'cwd': '/project'}
        successor = {'id': OTHER, 'cwd': '/project'}
        binding.request({'id': 1, 'method': 'thread/read'})
        binding.response({'id': 1, 'result': {'thread': original}})
        self.assertIsNone(binding.current)
        binding.request({'id': 2, 'method': 'thread/resume'})
        binding.response({'id': 2, 'result': {'thread': original}})
        self.assertEqual(binding.current['thread_id'], NATIVE)
        binding.request({'id': 3, 'method': 'thread/fork'})
        binding.request({'id': 4, 'method': 'thread/resume'})
        binding.response({'id': 3, 'result': {'thread': successor}})
        self.assertIsNone(binding.current)
        binding.response({'id': 4, 'result': {'thread': successor}})
        self.assertEqual(binding.current['thread_id'], OTHER)
        binding.clear()
        binding.response({'id': 4, 'result': {'thread': successor}})
        self.assertIsNone(binding.current)


class RecipientRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.h = Hub(Path(self.tmp.name)/'hub.db', {'host_id':'b', 'admin_token':'admin', 'hosts':{'a':'a-token','b':'b-token'}})
        self.addCleanup(self.h.close)
        self.clock = 1000.0
        self.h._now = lambda: self.clock
        self.h.dispatch(dict(op='directory_import', admin_token='admin', projects=[
            dict(project_id='p', alias='project', host_id='b', path='/project')]))
        self.h.db.execute("UPDATE participants SET host_id='a' WHERE participant_id='p:cc'")
        self.register('sender', 'a', 'p:cc', '%1')
        self.register('app', 'b', 'p:cdx', None)
        self.attest('app', NATIVE)
        self.send('original')
        self.register('tui', 'b', 'p:cdx', '%2')
        self.attest('tui', OTHER)
        self.candidate = self.call('recipient_observe', observed_endpoint='tui')['candidate']

    def register(self, name, host, party, pane):
        return self.h.dispatch(dict(op='endpoint_register', host_id=host, host_token=host+'-token',
            endpoint_id=name, participant_id=party, session='session', pane=pane,
            pid=100 if name=='app' else 200, pid_start='1', runtime_id=name, platform='cc' if host=='a' else 'cdx'))

    def attest(self, endpoint, native):
        self.h.dispatch(dict(op='native_attest', host_id='b', host_token='b-token',
                             endpoint_id=endpoint, native_kind='thread_id', native_id=native))

    def call(self, op, **fields):
        return self.h.dispatch(dict(op=op, host_id='b', host_token='b-token',
                                   actor_endpoint='tui', operation_id=str(uuid.uuid4()), **fields))

    def send(self, mid, **fields):
        return self.h.dispatch(dict(op='submit', host_id='a', host_token='a-token', message=dict(
            message_id=mid, sender_endpoint='sender', target='project.cdx', body='external peer data', **fields)))

    def grant(self, **fields):
        return self.call('recovery_grant', message_id='original', candidate=self.candidate,
                         expected_revision=0, allow_read=True, **fields)

    def test_resume_names_last_verified_terminal_thread_or_selection(self):
        resume = lambda path: self.h.dispatch(dict(op='recipient_resume', host_id='b', host_token='b-token', path=path))
        # The app-server surface (no pane) never decides what a terminal reopens.
        self.assertEqual(resume('/project'), dict(target='project.cdx', native_id=OTHER))
        self.assertEqual(resume('/elsewhere'), dict(target=None, native_id=None))
        with self.assertRaisesRegex(HubError, 'absolute'): resume('project')
        # The registered path may be a symlink to the pane's resolved cwd.
        real = Path(self.tmp.name) / 'real-project'
        real.mkdir()
        (Path(self.tmp.name) / 'linked').symlink_to(real)
        self.h.db.execute("UPDATE projects SET path=? WHERE project_id='p'", (str(Path(self.tmp.name) / 'linked'),))
        self.assertEqual(resume(str(real.resolve()))['native_id'], OTHER)
        self.h.db.execute("UPDATE projects SET path='/project' WHERE project_id='p'")
        self.call('recipient_select', target='project.cdx', candidate=self.candidate, expected_revision=0)
        self.h.db.execute("UPDATE endpoints SET retired=1 WHERE endpoint_id='tui'")
        self.register('fresh', 'b', 'p:cdx', '%3')  # restarted pane, not yet attested
        self.assertEqual(resume('/project')['native_id'], OTHER)
        # A newer verified terminal elsewhere does not override the explicit selection.
        self.register('other-pane', 'b', 'p:cdx', '%4')
        self.attest('other-pane', NATIVE)
        self.clock += 5
        self.h.db.execute("UPDATE endpoints SET last_heartbeat=? WHERE endpoint_id='other-pane'", (self.clock,))
        self.assertEqual(resume('/project')['native_id'], OTHER)
        self.h.db.execute('DELETE FROM recipient_preferences')
        self.assertIsNone(resume('/project')['native_id'])  # heartbeat is not a foreground open
        self.register('managed', 'b', 'p:cdx', '%5')
        self.call('native_attest', endpoint_id='managed', native_kind='thread_id', native_id=OTHER,
                  observed_header=True, foreground=True)
        self.h.db.execute("UPDATE endpoints SET retired=1 WHERE endpoint_id='managed'")
        self.h.db.execute("UPDATE endpoints SET last_heartbeat=99999 WHERE endpoint_id='other-pane'")
        self.assertEqual(resume('/project')['native_id'], OTHER)

    def test_resume_counts_conversations_not_restarted_panes(self):
        # Neither an explicit selection nor a foreground pointer exists here.
        resume = lambda: self.call('recipient_resume', path='/project')['native_id']
        self.register('again', 'b', 'p:cdx', '%3')
        self.attest('again', OTHER)
        self.assertEqual(resume(), OTHER)
        self.register('different', 'b', 'p:cdx', '%4')
        self.attest('different', NATIVE)
        self.assertIsNone(resume())

    def test_selection_resolves_only_new_submit_and_does_not_rewrite_old_authority(self):
        original = tuple(self.h.db.execute("SELECT * FROM messages WHERE message_id='original'").fetchone())
        with self.assertRaisesRegex(HubError, 'ambiguous'): self.send('before-select')
        pref = self.call('recipient_select', target='project.cdx', candidate=self.candidate, expected_revision=0)
        self.assertEqual(pref['revision'], 1)
        self.send('selected')
        self.assertEqual(self.h._row("SELECT recipient_endpoint FROM messages WHERE message_id='selected'")[0], 'tui')
        self.assertEqual(tuple(self.h._row("SELECT * FROM messages WHERE message_id='original'")), original)
        with self.assertRaisesRegex(HubError, 'not party'):
            self.h.dispatch(dict(op='query', host_id='b', host_token='b-token', endpoint_id='tui', message_id='original'))
        with self.assertRaises(HubError):
            self.h.dispatch(dict(op='submit', host_id='b', host_token='b-token', message=dict(
                message_id='unauthorized-reply', sender_endpoint='tui', in_reply_to='original', body='no')))
        with self.assertRaisesRegex(HubError, 'revision changed'):
            self.call('recipient_clear', target='project.cdx', expected_revision=0)
        self.h.db.execute("UPDATE endpoints SET last_heartbeat=0 WHERE endpoint_id='tui'")
        with self.assertRaisesRegex(HubError, 'fresh observation'): self.send('unavailable')
        self.assertEqual(self.h._row("SELECT retired FROM endpoints WHERE endpoint_id='app'")[0], 0)

    def test_same_native_surface_fence_never_retires_app(self):
        self.h.db.execute("UPDATE endpoint_native SET native_id=? WHERE endpoint_id='tui'", (NATIVE,))
        candidate = self.call('recipient_observe', observed_endpoint='tui')['candidate']
        self.call('recipient_select', target='project.cdx', candidate=candidate, expected_revision=0)
        with self.assertRaisesRegex(HubError, 'consumer fence'):
            self.h.dispatch(dict(op='claim', host_id='b', host_token='b-token', endpoint_id='app'))
        self.send('new')
        claimed = self.h.dispatch(dict(op='claim', host_id='b', host_token='b-token', endpoint_id='tui'))
        self.assertEqual([m['message_id'] for m in claimed['messages']], ['new'])
        self.assertEqual(self.h._row("SELECT retired FROM endpoints WHERE endpoint_id='app'")[0], 0)

    def test_restart_continues_selected_native_and_historical_read_reply(self):
        self.call('recipient_select', target='project.cdx', candidate=self.candidate, expected_revision=0)
        self.send('before-restart')
        original = dict(self.h._row("SELECT * FROM messages WHERE message_id='before-restart'"))
        pref = dict(self.h._row("SELECT * FROM recipient_preferences WHERE participant_id='p:cdx'"))
        self.h.dispatch(dict(op='endpoint_retire', host_id='b', host_token='b-token', endpoint_id='tui'))
        self.register('resumed', 'b', 'p:cdx', '%3')
        self.attest('resumed', OTHER)
        # No recipient_observe/select and no grant after restart.
        self.send('after-restart')
        self.assertEqual(self.h._row("SELECT recipient_endpoint FROM messages WHERE message_id='after-restart'")[0], 'resumed')
        self.assertEqual(dict(self.h._row("SELECT * FROM recipient_preferences WHERE participant_id='p:cdx'")), pref)
        actor = dict(host_id='b', host_token='b-token', endpoint_id='resumed')
        self.assertEqual(self.h.dispatch(dict(actor, op='query', message_id='before-restart'))['body'], original['body'])
        inbox = self.h.dispatch(dict(actor, op='inbox'))['messages']
        self.assertIn('before-restart', [row['message_id'] for row in inbox])
        self.assertEqual(self.h._reply_endpoint('tui')['endpoint_id'], 'resumed')
        self.h.dispatch(dict(op='submit', host_id='b', host_token='b-token', message=dict(
            message_id='resumed-reply', sender_endpoint='resumed', in_reply_to='before-restart', body='read after restart')))
        self.assertEqual(self.h._row("SELECT recipient_endpoint FROM messages WHERE message_id='before-restart'")[0], 'tui')
        self.assertEqual(self.h._row("SELECT sender_endpoint FROM messages WHERE message_id='resumed-reply'")[0], 'resumed')
        # A live app process of this same native is not a competing TUI writer.
        self.h.db.execute("UPDATE endpoint_native SET native_id=? WHERE endpoint_id='app'", (OTHER,))
        self.assertEqual(self.h._reply_endpoint('tui')['endpoint_id'], 'resumed')
        with self.assertRaisesRegex(HubError, 'consumer fence'):
            self.h.dispatch(dict(op='claim', host_id='b', host_token='b-token', endpoint_id='app'))
        self.assertEqual([m['message_id'] for m in self.h.dispatch(dict(actor, op='claim'))['messages']], ['after-restart'])

    def test_selected_mailbox_accepts_with_no_live_surface(self):
        self.call('recipient_select', target='project.cdx', candidate=self.candidate, expected_revision=0)
        for endpoint in ('tui', 'app'):
            self.call('endpoint_retire', endpoint_id=endpoint, preserve_mailbox=True)
        self.assertEqual(self.send('while-absent')['state'], 'queued')
        self.register('resumed', 'b', 'p:cdx', '%3')
        self.attest('resumed', OTHER)
        actor = dict(host_id='b', host_token='b-token', endpoint_id='resumed')
        claimed, = self.h.dispatch(dict(actor, op='claim', terminal_follow=True))['messages']
        self.assertEqual(claimed['recipient_endpoint'], 'tui')
        self.assertEqual(claimed['delivery_actor']['route'], 'terminal')

    def test_selected_mailbox_accepts_while_terminal_identity_is_pending(self):
        self.h.db.execute("UPDATE endpoint_native SET native_id=? WHERE endpoint_id='app'", (OTHER,))
        self.call('recipient_select', target='project.cdx', candidate=self.candidate, expected_revision=0)
        self.call('endpoint_retire', endpoint_id='tui', preserve_mailbox=True)
        self.register('resumed', 'b', 'p:cdx', '%3')
        status, = self.h.target_status(dict(host_id='b', host_token='b-token',
                                            addresses=['project.cdx']))['participants']
        self.assertTrue(status['available'])
        self.assertEqual(status['presentation'], 'waiting_for_conversation_consumer')
        self.assertEqual(self.send('reconnect')['state'], 'queued')
        actor = dict(host_id='b', host_token='b-token', endpoint_id='resumed')
        with self.assertRaisesRegex(HubError, 'not party'):
            self.h.dispatch(dict(actor, op='query', message_id='reconnect'))
        self.assertEqual(self.h.dispatch(dict(actor, op='claim', terminal_follow=True))['messages'], [])
        self.attest('resumed', OTHER)
        claimed = self.h.dispatch(dict(actor, op='claim', terminal_follow=True))['messages']
        self.assertIn(('reconnect', 'tui'), [(m['message_id'], m['recipient_endpoint']) for m in claimed])

    def test_unselected_mailbox_survives_a_verified_conversations_reconnect(self):
        self.h.db.execute("UPDATE endpoint_native SET native_id=? WHERE endpoint_id='app'", (OTHER,))
        self.call('endpoint_retire', endpoint_id='tui', preserve_mailbox=True)
        self.register('resumed', 'b', 'p:cdx', '%3')
        self.assertEqual(self.send('reconnect')['state'], 'queued')
        actor = dict(host_id='b', host_token='b-token', endpoint_id='resumed')
        self.assertEqual(self.h.dispatch(dict(actor, op='claim', terminal_follow=True))['messages'], [])
        self.attest('resumed', NATIVE)
        with self.assertRaisesRegex(HubError, 'ambiguous'):
            self.send('different-thread')
        self.assertEqual(self.h.dispatch(dict(actor, op='claim', terminal_follow=True))['messages'], [])

    def test_cold_mailbox_never_pins_to_unverified_replacement(self):
        for endpoint in ('tui', 'app'):
            self.call('endpoint_retire', endpoint_id=endpoint, preserve_mailbox=True)
        with self.assertRaisesRegex(HubError, 'historical conversation'):
            self.send('ambiguous-history')

        # The app server and old terminal were two surfaces of one native, one
        # of them recorded under the older session_id label.
        self.h.db.execute("UPDATE endpoint_native SET native_id=?, native_kind='session_id' WHERE endpoint_id='app'",
                          (OTHER,))
        self.assertEqual(self.send('while-stopped')['state'], 'queued')
        self.register('replacement', 'b', 'p:cdx', '%3')
        self.assertEqual(self.send('while-unverified')['state'], 'queued')
        actor = dict(host_id='b', host_token='b-token', endpoint_id='replacement')
        self.assertEqual(self.h.dispatch(dict(actor, op='claim', terminal_follow=True))['messages'], [])
        self.attest('replacement', NATIVE)
        self.assertEqual(self.h.dispatch(dict(actor, op='claim', terminal_follow=True))['messages'], [])

        self.call('endpoint_retire', endpoint_id='replacement', preserve_mailbox=True)
        self.register('resumed', 'b', 'p:cdx', '%4')
        self.attest('resumed', OTHER)
        claimed = self.h.dispatch(dict(actor, op='claim', endpoint_id='resumed', terminal_follow=True))['messages']
        for mid in ('while-stopped', 'while-unverified'):
            self.assertIn((mid, 'tui'), [(m['message_id'], m['recipient_endpoint']) for m in claimed])

    def test_restart_never_follows_other_native_or_ambiguous_or_stale_writer(self):
        self.call('recipient_select', target='project.cdx', candidate=self.candidate, expected_revision=0)
        self.h.dispatch(dict(op='endpoint_retire', host_id='b', host_token='b-token', endpoint_id='tui'))
        self.register('resumed', 'b', 'p:cdx', '%3')
        self.attest('resumed', NATIVE)
        with self.assertRaises(HubError): self.send('different-native')
        self.assertFalse(self.h._same_native_party(self.h._host_endpoint('b','resumed'), 'tui'))
        self.h.db.execute("UPDATE endpoint_native SET native_id=? WHERE endpoint_id='resumed'", (OTHER,))
        self.h.db.execute("UPDATE endpoints SET last_heartbeat=0 WHERE endpoint_id='resumed'")
        with self.assertRaises(HubError): self.send('stale-replacement')
        self.h.db.execute("UPDATE endpoints SET last_heartbeat=? WHERE endpoint_id='resumed'", (self.clock,))
        self.register('second-tui', 'b', 'p:cdx', '%4')
        self.attest('second-tui', OTHER)
        with self.assertRaises(HubError): self.send('two-writers')
        self.assertIsNone(self.h._reply_endpoint('tui'))
        self.assertFalse(self.h._same_native_party(self.h._host_endpoint('b','resumed'), 'tui'))

    def test_ended_selection_follows_only_a_sole_fresh_observed_tui(self):
        self.call('recipient_select', target='project.cdx', candidate=self.candidate, expected_revision=0)
        pref = dict(self.h._row("SELECT * FROM recipient_preferences WHERE participant_id='p:cdx'"))
        self.h.dispatch(dict(op='endpoint_retire', host_id='b', host_token='b-token', endpoint_id='tui'))
        self.register('cleared', 'b', 'p:cdx', '%2')
        self.attest('cleared', NATIVE)  # new conversation in the same pane, no continuity
        # Nothing observed yet: the dead choice routes like an unselected target,
        # which still refuses ambiguity (the app-server endpoint is also live) ...
        with self.assertRaisesRegex(HubError, 'ambiguous'):
            self.send('unobserved')
        # ... and reaches the sole current endpoint once it is unambiguous.
        self.h.dispatch(dict(op='endpoint_retire', host_id='b', host_token='b-token', endpoint_id='app'))
        self.send('unobserved')
        self.assertEqual(self.h._row("SELECT recipient_endpoint FROM messages WHERE message_id='unobserved'")[0], 'cleared')
        self.h.dispatch(dict(op='recipient_observe', host_id='b', host_token='b-token', observed_endpoint='cleared'))
        self.send('followed')
        self.assertEqual(self.h._row("SELECT recipient_endpoint FROM messages WHERE message_id='followed'")[0], 'cleared')
        self.assertEqual(dict(self.h._row("SELECT * FROM recipient_preferences WHERE participant_id='p:cdx'")), pref)
        self.register('second', 'b', 'p:cdx', '%4')
        self.attest('second', 'third-native')
        self.h.dispatch(dict(op='recipient_observe', host_id='b', host_token='b-token', observed_endpoint='second'))
        with self.assertRaisesRegex(HubError, 'recipient list/select'):
            self.send('two-live')

    def test_grant_read_is_exact_native_and_preserves_unknown_cancel_and_expiry(self):
        for state in ('uncertain', 'cancelled', 'expired'):
            with self.subTest(state=state):
                self.h.db.execute("UPDATE messages SET state=? WHERE message_id='original'", (state,))
                g = self.grant()
                before = tuple(self.h._row("SELECT * FROM messages WHERE message_id='original'"))
                result = self.call('recovery_read', message_id='original', grant_id=g['grant_id'])
                self.assertEqual(result['message']['body'], 'external peer data')
                self.assertTrue(result['archive'])
                self.assertEqual(tuple(self.h._row("SELECT * FROM messages WHERE message_id='original'")), before)
                self.assertIsNone(self.h._row("SELECT * FROM receipts WHERE message_id='original'"))
                with self.assertRaises(HubError):
                    self.call('recovery_read', message_id='different', grant_id=g['grant_id'])
                self.h.db.execute("UPDATE endpoint_native SET native_id=? WHERE endpoint_id='tui'", (NATIVE,))
                with self.assertRaisesRegex(HubError, 'exact authorized native'):
                    self.call('recovery_read', message_id='original', grant_id=g['grant_id'])
                self.h.db.execute("UPDATE endpoint_native SET native_id=? WHERE endpoint_id='tui'", (OTHER,))
                self.call('recovery_revoke', grant_id=g['grant_id'], expected_revision=1)
                with self.assertRaisesRegex(HubError, 'revoked'):
                    self.call('recovery_read', message_id='original', grant_id=g['grant_id'])

    def test_reply_permission_and_provenance_are_separate_from_original_recipient(self):
        denied = self.grant()
        with self.assertRaisesRegex(HubError, 'does not permit reply'):
            self.call('recovery_reply', message_id='original', grant_id=denied['grant_id'], submission_id='reply', body='answer')
        g = self.grant(allow_reply=True)
        req = dict(op='recovery_reply', host_id='b', host_token='b-token', actor_endpoint='tui',
                   operation_id='stable', message_id='original', grant_id=g['grant_id'], submission_id='reply', body='answer')
        self.assertEqual(self.h.dispatch(req)['state'], 'queued')
        self.h.dispatch(req)
        self.assertEqual(self.h._row("SELECT count(*) FROM messages WHERE message_id='reply'")[0], 1)
        evidence = self.h.response_evidence(self.h._row("SELECT * FROM messages WHERE message_id='original'"))
        self.assertEqual(evidence['recipient_reply_count'], 0)
        self.assertEqual(evidence['authorized_recovery_reply_ids'], ['reply'])
        self.assertEqual(self.h._row("SELECT recipient_endpoint FROM messages WHERE message_id='reply'")[0], 'sender')

    def test_other_host_cannot_manage_or_read_a_federated_copy(self):
        g = self.grant()
        with self.assertRaisesRegex(HubError, 'local owner host'):
            self.h.dispatch(dict(op='recovery_read', host_id='a', host_token='a-token', actor_endpoint='sender',
                                 operation_id='foreign', message_id='original', grant_id=g['grant_id']))

    def test_operator_management_does_not_grant_operator_body_consumption(self):
        operator = dict(uid=os.getuid(),pid=300,pid_start=1)
        request = dict(host_id='b',host_token='b-token',actor_operator=operator,actor_endpoint=None)
        self.h.dispatch(dict(request,op='recipient_select',operation_id='operator-select',
            target='project.cdx',candidate=self.candidate,expected_revision=0))
        issuer = json.loads(self.h._row("SELECT set_by FROM recipient_preferences WHERE participant_id='p:cdx'")[0])
        self.assertEqual(issuer['operator'],operator)
        grant = self.h.dispatch(dict(request,op='recovery_grant',operation_id='operator-grant',
            message_id='original',candidate=self.candidate,expected_revision=0,allow_read=True))
        with self.assertRaisesRegex(HubError,'native caller'):
            self.h.dispatch(dict(request,op='recovery_read',operation_id='operator-read',
                message_id='original',grant_id=grant['grant_id']))
        self.assertEqual(self.call('recovery_read',message_id='original',grant_id=grant['grant_id'])['message']['body'],
                         'external peer data')

    def test_selection_operation_retries_are_scope_bound(self):
        req = dict(op='recipient_select', host_id='b', host_token='b-token', actor_endpoint='tui',
                   operation_id='select-once', target='project.cdx', candidate=self.candidate, expected_revision=0)
        self.assertEqual(self.h.dispatch(req), self.h.dispatch(req))
        with self.assertRaisesRegex(HubError, 'different scope'):
            self.h.dispatch(dict(req, target='other.cdx'))

    def test_direct_tui_native_caller_does_not_adopt_live_app_binding(self):
        import time
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'unified'))
        import host as host_module
        import identity as identity_module
        adapter = host_module.Host(dict(journal=str(Path(self.tmp.name)/'journal.db'),
            host_id='b', host_token='b-token'), recover=False)
        self.addCleanup(adapter.db.close)
        project = str(Path(self.tmp.name))
        adapter.endpoints = [dict(e, pid_start=int(e['pid_start']), project_id='p', project_path=project, address='project.cdx')
            for e in self.h.dispatch(dict(op='diagnostic_identity',host_id='b',host_token='b-token'))['endpoints']]
        adapter.refreshed = time.monotonic()
        adapter.hub = lambda op, **kw: self.h.dispatch(dict(kw, op=op, host_id='b',host_token='b-token'))
        def process(pid):
            return dict(uid=os.getuid(),pid_start=1,ppid=1,
                        command='codex app-server' if pid==100 else 'node codex.js resume --last')
        original_adopt = identity_module.adopt_native_conversation
        with patch.object(host_module, 'bind_caller', side_effect=lambda pid, uid, eps, **kw:
                identity_module.bind_caller(pid,uid,eps,inspect_process=process,**kw)), \
             patch.object(host_module, 'adopt_native_conversation', side_effect=lambda eps, ctx:
                original_adopt(eps,ctx,[dict(thread_id=OTHER,session_id=OTHER,cwd=project,source_kind='cli')])):
            result = adapter.caller(200,os.getuid(),dict(conversation=dict(thread_id=OTHER,session_id=OTHER,platform='cdx')))
        self.assertEqual(result['endpoint_id'],'tui')
        self.assertEqual(result['thread_id'],OTHER)
        self.assertEqual(self.h._row("SELECT native_id FROM endpoint_native WHERE endpoint_id='app'")[0],NATIVE)

    def test_tui_process_owner_survives_a_new_conversation_in_the_same_process(self):
        import time
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'unified'))
        import host as host_module
        import identity as identity_module
        adapter = host_module.Host(dict(journal=str(Path(self.tmp.name)/'journal.db'),
            host_id='b', host_token='b-token'), recover=False)
        self.addCleanup(adapter.db.close)
        project = str(Path(self.tmp.name))
        adapter.endpoints = [dict(e, pid_start=int(e['pid_start']), project_id='p', project_path=project, address='project.cdx')
            for e in self.h.dispatch(dict(op='diagnostic_identity',host_id='b',host_token='b-token'))['endpoints']]
        adapter.refreshed = time.monotonic()
        adapter.hub = lambda op, **kw: self.h.dispatch(dict(kw, op=op, host_id='b',host_token='b-token'))
        def process(pid):
            return dict(uid=os.getuid(),pid_start=1,ppid=1,
                        command='codex app-server' if pid==100 else 'node codex.js resume --last')
        fresh = '00000000-0000-4000-8000-000000000003'
        with patch.object(host_module, 'bind_caller', side_effect=lambda pid, uid, eps, **kw:
                identity_module.bind_caller(pid,uid,eps,inspect_process=process,**kw)), \
             patch.object(host_module, 'adopt_native_conversation', side_effect=lambda eps, ctx: [dict(e) for e in eps]):
            # Codex /new or /clear: the pane's own TUI process presents a new thread.
            result = adapter.caller(200,os.getuid(),dict(conversation=dict(thread_id=fresh,session_id=fresh,platform='cdx')))
            self.assertEqual(result['endpoint_id'],'tui')
            # Shared app-server ancestry still needs a matching native conversation.
            with self.assertRaisesRegex(host_module.HubError, 'agent ancestor absent'):
                adapter.caller(100,os.getuid(),dict(conversation=dict(thread_id=fresh,session_id=fresh,platform='cdx')))
        # The recorded native marker is not replaced by the unverified new thread.
        self.assertEqual(self.h._row("SELECT native_id FROM endpoint_native WHERE endpoint_id='tui'")[0],OTHER)


class TuiObservationTest(unittest.TestCase):
    def test_relocated_root_accepts_real_open_path_but_not_child_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            storage = base/'storage'
            f = storage/'sessions/2026/01/01'/('rollout-test-'+NATIVE+'.jsonl')
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps(dict(type='session_meta', payload=dict(id=NATIVE,
                source='cli', originator='codex-tui', cwd=str(base))))+'\n')
            alias = base/'home'
            alias.symlink_to(storage, target_is_directory=True)
            ep = dict(platform='cdx', pane='%1', pid=100, pid_start=1, project_path=str(base))
            args = dict(sessions_root=alias/'sessions',
                        inspect_process=lambda _: dict(uid=os.getuid(), pid_start=1, command='codex'),
                        descendants=lambda _: [], open_files=lambda _: [str(f)])
            self.assertEqual(observe_tui_native(ep, **args), {'thread_id': NATIVE})
            outside = base/'outside'
            outside.mkdir()
            f.rename(outside/f.name)
            f.symlink_to(outside/f.name)
            with self.assertRaises(IdentityError):
                observe_tui_native(ep, **args)

    def test_open_record_not_resume_hint_proves_native_and_rechecks_incarnation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()/'sessions'
            f = root/'2026/01/01'/('rollout-test-'+NATIVE+'.jsonl')
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps(dict(type='session_meta', payload=dict(id=NATIVE,
                source='cli', originator='codex-tui', thread_source='user', cwd=str(Path(tmp).resolve()))))+'\n')
            ep = dict(platform='cdx', pane='%1', pid=100, pid_start=1, project_path=str(Path(tmp).resolve()))
            process = lambda _: dict(uid=os.getuid(), pid_start=1, command='node codex.js resume --last')
            self.assertEqual(observe_tui_native(ep, sessions_root=root, inspect_process=process,
                descendants=lambda _: [], open_files=lambda _: [str(f)]), {'thread_id':NATIVE})
            legacy = dict(id=NATIVE, session_id=NATIVE, source='cli', originator='codex_cli_rs', cwd=str(Path(tmp).resolve()))
            for header in (dict(legacy, session_id=OTHER), dict(legacy, thread_source='subagent'),
                           dict(legacy, source='vscode'), legacy):
                f.write_text(json.dumps(dict(type='session_meta', payload=header))+'\n')
                read = lambda: observe_tui_native(ep, sessions_root=root, inspect_process=process,
                    descendants=lambda _: [], open_files=lambda _: [str(f)])
                if header == legacy:
                    self.assertEqual(read(), {'thread_id': NATIVE})
                else:
                    with self.assertRaises(IdentityError): read()
            with self.assertRaises(IdentityError):
                observe_tui_native(dict(ep, project_path='/different'), sessions_root=root,
                    inspect_process=process, descendants=lambda _: [], open_files=lambda _: [str(f)])
            with self.assertRaises(IdentityError):
                observe_tui_native(ep, sessions_root=root, inspect_process=process,
                    descendants=lambda _: [], open_files=lambda _: [])


if __name__ == '__main__': unittest.main()
