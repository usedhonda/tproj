#!/usr/bin/env python3
"""Protected mailbox transitions and terminal adapter integration, no live sends."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'unified'
sys.path.insert(0, str(ROOT))
from hub import Hub
from host import Host, paste_parts
from protocol import HubError
from receipt import normalize_prompt


class Integration(unittest.TestCase):
    def test_reply_after_alias_rename_probe_claim_and_retirement(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub(Path(tmp)/'hub.db', {'admin_token':'admin','hosts':{'h':'token'},'probe_message_ids':['m','r']})
            call=lambda op,**kw:hub.dispatch(dict(kw,op=op,host_id='h',host_token='token'))
            projects=[dict(project_id='p',alias='project',host_id='h',path='/project')]
            hub.directory_import(dict(admin_token='admin',projects=projects))
            for side in ('cc','cdx'):
                call('endpoint_register',endpoint_id=side,participant_id='p:'+side,session='s',pane='%1',pid=10,pid_start='1',runtime_id=side,platform=side)
            hub.dispatch(dict(op='maintenance',admin_token='admin',mode='probe'))
            call('submit',message=dict(message_id='m',sender_endpoint='cc',target='cdx',body='a\n$ `literal`'))
            self.assertEqual(len(call('claim',endpoint_id='cdx',limit=1)['messages']),1)
            projects[0]['alias']='renamed'
            hub.directory_import(dict(admin_token='admin',projects=projects,expected_revision=1))
            call('submit',message=dict(message_id='r',in_reply_to='m',sender_endpoint='cdx',body='back'))
            reply=call('query',message_id='r',endpoint_id='cc')
            self.assertEqual((reply['recipient_endpoint'],reply['thread_id'],reply['target_address']),('cc','m','renamed.cc'))
            call('receipt',endpoint_id='cdx',message_id='m',state='presented')
            with self.assertRaises(HubError):call('receipt',endpoint_id='cdx',message_id='m',state='uncertain')
            call('endpoint_retire',endpoint_id='cc')
            with self.assertRaises(HubError):call('submit',message=dict(message_id='m',sender_endpoint='cc',target='cdx',body='a\n$ `literal`'))
            hub.close()

    def test_host_submission_and_exact_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            host=Host({'journal':str(Path(tmp)/'journal.db')})
            ep={'endpoint_id':'e','runtime_id':'runtime'}
            host.caller=lambda pid,uid,req:ep
            calls=[]
            host.hub=lambda op,**args:calls.append((op,args)) or {'state':'queued'}
            req=dict(op='send',submission_id='id',target='target.cc',body='line\nline')
            host.dispatch(req,os.getpid(),os.getuid())
            with self.assertRaises(HubError):host.dispatch(dict(req,body='changed'),os.getpid(),os.getuid())
            import hashlib
            prompt='[tproj-message:m] literal'
            host.db.execute('INSERT INTO deliveries VALUES(?,?,?,?,?,?)',('m','e','{}','dispatching',hashlib.sha256(prompt.encode()).hexdigest(),0));host.db.commit()
            with self.assertRaises(HubError):host.dispatch(dict(op='prompt_receipt',message_id='m',runtime_id='runtime',prompt='wrong'),os.getpid(),os.getuid())
            host.dispatch(dict(op='prompt_receipt',message_id='m',runtime_id='runtime',prompt=prompt),os.getpid(),os.getuid())
            self.assertEqual(calls[-1][1]['state'],'presented')
            host.db.close()

    def test_native_paste_receipt_keeps_sender_marker(self):
        header='[from:project.cc] [tproj-message:message]'
        body='line1\nline2'
        wrapped=header+' \n\n<pasted_content id="abc">\n'+body+'\n</pasted_content id="abc">\n'
        self.assertEqual(normalize_prompt(wrapped),header+' '+body)
        self.assertTrue(normalize_prompt(wrapped).startswith('[from:'))
        literal, pasted = paste_parts('cdx', header+' ', body)
        self.assertEqual(literal, '')
        self.assertEqual(pasted, header+' '+body)
        literal, pasted = paste_parts('cc', header+' ', body)
        self.assertEqual(normalize_prompt(literal+'<pasted_content id="x">\n'+pasted+'\n</pasted_content id="x">'), header+' '+body)

    def test_terminal_resume_guards_draft_then_delivers_original_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub = Hub(root/'hub.db', {'admin_token': 'admin', 'hosts': {'h': 'token'}})
            host = Host({'journal': str(root/'journal.db')})
            self.addCleanup(hub.close)
            self.addCleanup(host.db.close)
            call = lambda op, **kw: hub.dispatch(dict(kw, op=op, host_id='h', host_token='token'))
            host.hub = call
            outbound = dict(submission_id='outbound', target='project.cc', body='same envelope')
            hub.directory_import(dict(admin_token='admin', projects=[
                dict(project_id='p', alias='project', host_id='h', path=tmp)]))
            for eid, role in (('sender', 'cc'), ('old', 'cdx'), ('resumed', 'cdx')):
                if eid == 'resumed':
                    call('submit', message=dict(message_id='m', sender_endpoint='sender',
                                               target='cdx', body='immutable body'))
                    host.submit({'endpoint_id': 'old', 'platform': 'cdx'}, outbound)
                    call('endpoint_retire', endpoint_id='old', preserve_mailbox=True)
                call('endpoint_register', endpoint_id=eid, participant_id='p:'+role,
                     session=eid, pane='%1', pid=10, pid_start=1, runtime_id=eid, platform=role)
                if role == 'cdx':
                    call('native_attest', endpoint_id=eid, native_kind='thread_id', native_id='exact-chat')
            ep = dict(hub._row("SELECT * FROM endpoints WHERE endpoint_id='resumed'"),
                      pid_start=1, project_path=tmp)
            sender = dict(hub._row("SELECT * FROM endpoints WHERE endpoint_id='sender'"), pid_start=1)
            host.endpoints = [ep, sender]
            host.refreshed = time.monotonic()
            cache = root/'.local/state/tproj/cc-cache'/(hashlib.sha256(b'sender').hexdigest()+'.json')
            cache.parent.mkdir(parents=True)
            cache.write_text(json.dumps(dict(pane_id='%1', turn_state='running',
                last_user_prompt_at=time.time()-3600, observed_at=time.time())))
            captured = []
            guard_code = 1
            def run(argv, **kwargs):
                if argv[0] == 'bash':
                    return subprocess.CompletedProcess(argv, guard_code)
                if argv[0:2] == ['tmux', 'load-buffer']:
                    captured.append(kwargs['input'].decode())
                self.assertEqual(argv[0], 'tmux')
                return subprocess.CompletedProcess(argv, 0)
            with (patch('identity._process_info', return_value={'pid_start': 1}),
                  patch('identity.observe_tui_native', return_value={'thread_id': 'exact-chat'}),
                  patch('host.subprocess.run', side_effect=run), patch('host.time.sleep'),
                  patch.object(Path, 'home', return_value=root),
                  patch('host.codex_transcript_presented', return_value=False)):
                host._deliver_endpoint(sender)
                outbound_status = call('query', endpoint_id='sender', message_id='outbound')
                self.assertEqual(outbound_status['delivery_reason'], 'draft_protected')
                host._deliver_endpoint(ep)
                waiting = call('query', endpoint_id='resumed', message_id='m')
                self.assertEqual(waiting['delivery_reason'], 'draft_protected')
                self.assertEqual(captured, [])
                guard_code = 0
                # The normal scan wraps when it reaches the end of this page.
                host._deliver_endpoint(ep)
                host._deliver_endpoint(ep)
                self.assertEqual(len(captured), 1)
                self.assertIn('[tproj-message:m] immutable body', captured[0])
                host._deliver_endpoint(ep)
                self.assertEqual(len(captured), 1)
            self.assertEqual(hub._row("SELECT recipient_endpoint FROM messages WHERE message_id='m'")[0], 'old')
            self.assertTrue(host.submit(ep, outbound)['duplicate'])
            self.assertEqual(hub._row("SELECT sender_endpoint FROM messages WHERE message_id='outbound'")[0], 'old')

    def test_relative_status_uses_authenticated_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            host=Host({'journal':str(Path(tmp)/'journal.db')})
            host.caller=lambda pid,uid,req:dict(project_id='remote-project')
            host.hub=lambda op,**kw:dict(participants=[dict(participant_id='local-project:cdx',address='local.cdx'),dict(participant_id='remote-project:cdx',address='remote.cdx')])
            result=host.dispatch(dict(op='status',target='cdx'),os.getpid(),os.getuid())
            self.assertEqual(result['address'],'remote.cdx')
            host.db.close()

    def test_guard_never_accepts_fresh_idle_draft_or_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool=Path(tmp)/'tmux'
            tool.write_text('#!/bin/bash\ncase "$1" in display-message) echo 0;; show-options) echo idle;; capture-pane) cat "$FIXTURE";; esac\n');tool.chmod(0o755)
            fixture=Path(tmp)/'capture'; env=dict(os.environ,PATH=tmp+':'+os.environ['PATH'],FIXTURE=str(fixture))
            for capture,safe in [('❯ \n',True),('❯ user draft\n',False),('❯ \nsecond line draft\n',False),('Permission required\n❯ Allow command\n  Deny\n',False)]:
                fixture.write_text(capture)
                result=subprocess.run(['bash',str(ROOT/'terminal-guard.sh'),'%1'],env=env,capture_output=True,text=True)
                self.assertEqual(result.returncode==0,safe,result.stdout+result.stderr)

    def test_live_composer_above_long_footer(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool=Path(tmp)/'tmux'
            tool.write_text('#!/bin/bash\ncase "$1" in display-message) printf "%s\\n" "$CURSOR_INFO";; capture-pane) cat "$FIXTURE";; esac\n')
            tool.chmod(0o755)
            fixture=Path(tmp)/'capture'
            footer='─'*20+'\n'+'status row\n'*10+'\n\n'
            env=dict(os.environ,PATH=tmp+':'+os.environ['PATH'],FIXTURE=str(fixture))
            script='source "$1"; measure_input_line_draft %1; printf "%s" "$INPUT_DRAFT_RESULT"'
            cases=[('❯ \x1b[2mSuggested question\x1b[0m\n','clear'),
                   ('❯ actual unsent draft\n','draft'),('❯ \n','clear')]
            for prompt,expected in cases:
                capture='history\nold output\n'+prompt+footer
                fixture.write_text(capture)
                env['CURSOR_INFO']='0 '+str(len((prompt+footer).splitlines()))
                result=subprocess.run(['bash','-c',script,'_',str(ROOT/'terminal-parser.sh')],env=env,capture_output=True,text=True)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertEqual(result.stdout,expected)
            # A historical native marker not under the cursor remains untrusted.
            env['CURSOR_INFO']='1 '+str(len((prompt+footer).splitlines()))
            result=subprocess.run(['bash','-c',script,'_',str(ROOT/'terminal-parser.sh')],env=env,capture_output=True,text=True)
            self.assertEqual(result.stdout,'unknown')

if __name__=='__main__':unittest.main()
