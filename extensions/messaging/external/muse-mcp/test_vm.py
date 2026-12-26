import asyncio
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parent))
import vm_client
import vm_poll


@unittest.skipUnless(sys.version_info >= (3, 11), 'VM connector requires Python 3.11+')
class VMTests(unittest.TestCase):
    def test_stdio_child_inherits_only_current_runtime_proxy_not_other_secrets(self):
        captured = {}
        class Result:
            tools = []
            def model_dump(self, **kw): return {'tools': []}
        class Client:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def list_tools(self, **kw): return Result()
        def parameters(**kw): captured.update(kw); return object()
        sdk = types.ModuleType('mcp'); sdk.Client = Client
        client = types.ModuleType('mcp.client')
        stdio = types.ModuleType('mcp.client.stdio'); stdio.StdioServerParameters = parameters
        proxy = 'http://fixture-context:fixture@proxy.invalid:3128'
        with patch.dict(sys.modules, {'mcp':sdk, 'mcp.client':client, 'mcp.client.stdio':stdio}), patch.dict(vm_client.os.environ, {'HTTPS_PROXY':proxy,'UNRELATED_SECRET':'never-forward'}, clear=True):
            asyncio.run(vm_client.invoke(Path('fixed-profile')))
            self.assertEqual(captured['env'], {'HTTPS_PROXY':proxy})
            self.assertNotIn(proxy, captured['args'])
        with patch.dict(sys.modules, {'mcp':sdk, 'mcp.client':client, 'mcp.client.stdio':stdio}), patch.dict(vm_client.os.environ, {}, clear=True):
            with self.assertRaises(ValueError): asyncio.run(vm_client.invoke(Path('fixed-profile')))

    def test_empty_terminal_and_single_active_detection_survive_restart(self):
        row = dict(message_id='probe', thread_id='probe', sequence=8, state='accepted', expires_at=900)
        first = vm_poll.decide({}, {'pending':[row], 'next_cursor':8}, 100)
        self.assertEqual(first['decision'], 'wake')
        state = json.loads(json.dumps(first['state']))
        second = vm_poll.decide(state, {'pending':[row], 'next_cursor':8}, 115)
        self.assertEqual(second['decision'], 'silent')
        stalled = vm_poll.decide(state, {'pending':[row], 'next_cursor':8}, 281)
        self.assertEqual(stalled['reason'], 'tproj-consumer-stalled')
        self.assertEqual(vm_poll.decide(stalled['state'], {'pending':[row]}, 300)['decision'], 'silent')
        done = vm_poll.decide(state, {'pending':[dict(row,state='presented')], 'next_cursor':8}, 150)
        self.assertNotIn('active', done['state']); self.assertEqual(done['state']['cursor'],8)
        self.assertEqual(vm_poll.decide(done['state'], {'pending':[], 'next_cursor':8}, 200)['decision'],'silent')

    def test_stalled_first_row_does_not_hide_next_or_advance_cursor(self):
        first, second = [dict(message_id=str(i), sequence=i, state='accepted', body='private') for i in (1,2)]
        page = {'pending':[first,second], 'next_cursor':2}
        state = {}
        for now, expected in [(0,'1'),(180,'1'),(200,None),(360,'2'),(550,None)]:
            result = vm_poll.decide(state, page, now)
            state = json.loads(json.dumps(result['state']))
            self.assertEqual(result.get('payload',{}).get('message_id'), expected)
            self.assertNotIn('private', json.dumps(result))
            self.assertEqual(state['cursor'], 0)
            self.assertEqual(state['active']['message_id'], '1')
        first['state']='presented'
        advanced = vm_poll.decide(state, page, 560)
        self.assertEqual(advanced['decision'], 'silent')
        self.assertEqual(advanced['state']['cursor'], 1)
        self.assertEqual(advanced['state']['active']['message_id'], '2')

    def test_later_rows_expire_and_hand_over_after_restart(self):
        # Row 1 stalls, 2 is presented, 3 expires exactly at the second hint.
        rows = [dict(message_id=str(i), sequence=i, state='accepted') for i in range(1, 6)]
        rows[1]['state'] = 'presented'
        rows[2]['expires_at'] = 360
        state = {}
        for now, expected, cursor, active in [
                (0, '1', 0, '1'), (180, '1', 0, '1'), (360, '4', 0, '1'), (539, None, 0, '1'),
                (540, '5', 0, '1'), (541, None, 3, '4'), (542, None, 4, '5')]:
            with self.subTest(now=now):
                if now == 541: rows[0]['state'] = 'presented'
                if now == 542: rows[3]['state'] = 'presented'
                result = vm_poll.decide(state, dict(pending=rows, next_cursor=5), now)
                state = json.loads(json.dumps(result['state']))
                self.assertEqual((result.get('payload', {}).get('message_id'), state['cursor'],
                                  state['active']['message_id']), (expected, cursor, active))

    def test_exact_expiry_cursor_and_recovery_boundaries(self):
        row = lambda i, **kw: dict(dict(message_id=str(i), sequence=i, state='accepted'), **kw)
        held = dict(message_id='1', sequence=1, notified_at=0)
        cases = [
            ('held row expiring now releases the next', dict(cursor=0, active=held),
             [row(1, expires_at=100), row(2)], 100, '2'),
            ('new row expiring now is skipped', {}, [row(1, expires_at=100), row(2)], 100, '2'),
            ('finished new row is skipped', {}, [row(1, state='presented'), row(2)], 100, '2'),
            ('row at the cursor is never repeated', dict(cursor=1), [row(1), row(2)], 100, '2'),
            ('second recovery waits', dict(cursor=0, error_notified=True, active=dict(
                held, notified_at=179, stalled_notified=True, recovery_notified_at=0)), [row(1)], 179, None),
            ('second recovery is due', dict(cursor=0, error_notified=True, active=dict(
                held, notified_at=179, stalled_notified=True, recovery_notified_at=0)), [row(1)], 180, '1'),
        ]
        for label, state, rows, now, expected in cases:
            with self.subTest(label):
                result = vm_poll.decide(state, dict(pending=rows, next_cursor=2), now)
                self.assertEqual(result.get('payload', {}).get('message_id'), expected)

    def test_transport_failure_never_replays_uncertain_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);ssh=root/'ssh';ssh.write_text('fixture');ssh.chmod(0o600)
            config=root/'client.json';config.write_text(json.dumps(dict(ssh_config=str(ssh),ssh_host='tproj-msg-muse')));config.chmod(0o600)
            args=root/'args.json';args.write_text(json.dumps(dict(message_id='original',body='fixture',submission_id='stable-reply')))
            async def fail(*a,**kw):raise TimeoutError()
            with patch.object(vm_client,'invoke',side_effect=fail) as invoke, contextlib.redirect_stdout(io.StringIO()) as output:
                rc=vm_client.main(['--config',str(config),'call-tool','--name','tproj_reply','--arguments-file',str(args)])
            self.assertEqual(rc,1);self.assertEqual(invoke.call_count,1)
            error=json.loads(output.getvalue())['error']
            self.assertEqual(error['outcome'],'unknown');self.assertEqual(error['submission_id'],'stable-reply')
            self.assertFalse(error['replayed'])

    def test_connection_outage_alert_once_preserves_active_state(self):
        state={'cursor':5,'active':{'message_id':'held','sequence':6,'notified_at':1,'stalled_notified':True}}
        with patch.object(vm_poll,'load_config',side_effect=OSError()):
            first=vm_poll.detect(Path('unused'),state)
            again=vm_poll.detect(Path('unused'),first['state'])
        self.assertEqual(first['decision'],'wake');self.assertEqual(again['decision'],'silent')
        self.assertEqual(again['state']['active'],state['active'])
        page={'pending':[dict(message_id='held',sequence=6,state='accepted',expires_at=1000)],'next_cursor':6}
        restored=vm_poll.decide(again['state'],page,400)
        self.assertEqual(restored['reason'],'tproj-consumer-stalled')
        self.assertEqual(restored['payload'],{'message_id':'held','action':'inspect_existing_work_not_resend'})
        self.assertEqual(restored['state']['cursor'],5)
        self.assertNotIn('error_notified',restored['state'])
        flapped=dict(restored['state'],error_notified=True)
        self.assertEqual(vm_poll.decide(flapped,page,430)['decision'],'silent')
        self.assertEqual(vm_poll.decide(again['state'],page,1100)['decision'],'silent')

    def test_queued_pages_restart_outage_and_expiry_never_skip_next_message(self):
        def row(mid, seq, **kw):
            return dict(message_id=mid, thread_id=mid, sequence=seq,
                        sender_address='project.cdx', state='accepted', expires_at=900, **kw)
        first, second = row('first', 10), row('second', 11)
        page = {'pending': [first, second], 'next_cursor': 100}
        event = vm_poll.decide({'cursor': 9}, page, 100)
        self.assertEqual(event['payload']['message_id'], 'first')
        # Persist/reload exactly as a hook restart does. A later page cursor
        # must not consume the second message before the first one is handled.
        state = json.loads(json.dumps(event['state']))
        self.assertEqual(state['cursor'], 9)
        with patch.object(vm_poll, 'load_config', side_effect=OSError()):
            failed = vm_poll.detect(Path('unused'), state, now=110)
            repeated = vm_poll.detect(Path('unused'), failed['state'], now=120)
        self.assertEqual(failed['decision'], 'wake')
        self.assertEqual(repeated['decision'], 'silent')
        resumed = vm_poll.decide(repeated['state'], page, 130)
        self.assertEqual(resumed['reason'], 'tproj-consumer-stalled')
        self.assertEqual(resumed['payload']['message_id'], 'first')
        self.assertNotIn('error_notified', resumed['state'])
        for state_after_first in ['presented', 'expired', 'cancelled', 'uncertain']:
            with self.subTest(state_after_first=state_after_first):
                changed = dict(first, state=state_after_first)
                if state_after_first == 'uncertain':
                    changed['expires_at'] = 140
                next_event = vm_poll.decide(resumed['state'],
                    {'pending': [changed, second], 'next_cursor': 100}, 150)
                self.assertEqual(next_event['payload']['message_id'], 'second')
                self.assertEqual(next_event['state']['cursor'], 10)
                done = vm_poll.decide(next_event['state'],
                    {'pending': [], 'next_cursor': 100}, 160)
                self.assertEqual(done['state'], {'cursor': 100})
                self.assertEqual(done['decision'], 'silent')

class KeyPolicyTests(unittest.TestCase):
    def test_key_install_checks_current_write_policy_without_changing_enrollment(self):
        spec=importlib.util.spec_from_file_location('enroll_key',Path(__file__).with_name('enroll.py'))
        enroll=importlib.util.module_from_spec(spec);spec.loader.exec_module(enroll)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);host=root/'host.json'
            parent=dict(service_id='muse',address='muse',participant_id='muse-service',service_token='fixture',binding_generation='generation',allowed_addresses=['project.cdx'],read_only=False,bridge_socket='bridge')
            child={k:parent[k] for k in ('service_id','address','participant_id','bridge_socket','read_only')}
            for path,value in [(root/'parent.json',parent),(root/'client.json',child),(host,{'services':{'muse':enroll.service(parent)}})]:
                path.write_text(json.dumps(value));path.chmod(0o600)
            original=host.read_bytes()
            with patch.object(enroll,'host_ready'),patch.object(enroll,'register_participant',return_value=True):
                self.assertTrue(enroll.key_enrollment(host,root));self.assertEqual(host.read_bytes(),original)
                child['read_only']=True;(root/'client.json').write_text(json.dumps(child))
                with self.assertRaises(enroll.EnrollmentError):enroll.key_enrollment(host,root)


if __name__=='__main__':unittest.main()
