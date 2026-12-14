#!/usr/bin/env python3
"""tproj-msg-check reports running-but-undeliverable panes and nothing else."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader('msg_check', str(ROOT / 'bin/tproj-msg-check'))
spec = importlib.util.spec_from_loader('msg_check', loader)
check = importlib.util.module_from_spec(spec)
loader.exec_module(check)


def row(address, state='ready', presentation=None, seen=0.0, entity='project_session'):
    value = dict(address=address, state=state, entity_type=entity,
                 sessions=[dict(session='s', pane='%1', last_seen=seen)] if seen is not None else [])
    if presentation:
        value['presentation'] = presentation
    return value


class MsgCheckTest(unittest.TestCase):
    def test_only_running_undeliverable_project_panes(self):
        now = 1000.0
        directory = {'participants': [
            row('ok.cdx', seen=now),
            row('ambiguous.cdx', 'ambiguous_target', seen=now - 5),
            row('waiting.cdx', presentation='waiting_for_conversation_consumer', seen=now),
            row('stopped.cdx', 'no_recipient', seen=now - 3600),     # not running
            row('closed.cdx', 'no_recipient', seen=None),             # no session at all
            row('fixture-service', 'endpoint_unavailable', seen=now, entity='service'),
        ]}
        self.assertEqual(check.problems(directory, now), [
            ('ambiguous.cdx', 'ambiguous_target'),
            ('waiting.cdx', 'waiting_for_conversation_consumer')])

    def test_cli_exit_status_and_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = root / 'tproj-msg'
            env = dict(os.environ, PATH=str(root) + ':/usr/bin:/bin')
            run = lambda: subprocess.run([str(ROOT / 'bin/tproj-msg-check')], env=env,
                                         capture_output=True, text=True, timeout=10)
            for participants, code in (([row('ok.cdx', seen=time.time())], 0),
                                       ([row('bad.cdx', 'ambiguous_target', seen=time.time())], 1)):
                fake.write_text('#!/bin/sh\ncat <<"EOF"\n' + json.dumps({'participants': participants}) + '\nEOF\n')
                fake.chmod(0o755)
                self.assertEqual(run().returncode, code)
            fake.write_text('#!/bin/sh\nexit 3\n')
            self.assertEqual(run().returncode, 2)


if __name__ == '__main__':
    unittest.main()
