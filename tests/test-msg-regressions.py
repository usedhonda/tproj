#!/usr/bin/env python3
"""Offline MSG cases. See docs/msg-regressions.md for the evidence rubric."""
import json
from pathlib import Path
import runpy
import sys
import unittest

MESSAGING = Path(__file__).resolve().parents[1] / 'extensions' / 'messaging'
fixtures = runpy.run_path(str(MESSAGING / 'tests' / 'test-recipient-recovery.py'))
sys.path.insert(0, str(MESSAGING / 'external' / 'muse-mcp'))
import vm_poll


class MsgRegressionTest(unittest.TestCase):
    def test_stalled_page_progress_after_restart(self):
        rows = [dict(message_id=str(i), sequence=i, state='accepted', body='hidden')
                for i in range(1, 6)]
        rows[1]['state'] = 'presented'
        rows[2]['expires_at'] = 360
        page = dict(pending=rows, next_cursor=5)
        state = {}

        def poll(now, decision, message, cursor, active):
            nonlocal state
            result = vm_poll.decide(state, page, now)
            self.assertNotIn('hidden', json.dumps(result))
            state = json.loads(json.dumps(result['state']))
            self.assertEqual((result['decision'], result.get('payload', {}).get('message_id'),
                              state['cursor'], state['active']['message_id']),
                             (decision, message, cursor, active), f't={now}')
            return result

        poll(0, 'wake', '1', 0, '1')
        stalled = poll(180, 'wake', '1', 0, '1')
        self.assertEqual(stalled['payload']['action'], 'inspect_existing_work_not_resend')
        poll(360, 'wake', '4', 0, '1')
        poll(539, 'silent', None, 0, '1')
        poll(540, 'wake', '5', 0, '1')
        rows[0]['state'] = 'presented'
        poll(541, 'silent', None, 3, '4')
        rows[3]['state'] = 'presented'
        poll(542, 'silent', None, 4, '5')

    def test_history_counts_conversations_before_limiting_candidates(self):
        hub = fixtures['RecipientRecoveryTest']()
        self.addCleanup(hub.doCleanups)
        hub.setUp()

        def resume():
            return hub.call('recipient_resume', path='/project')['native_id']

        # No explicit selection or foreground pointer. A pane restart adds
        # another endpoint for the same thread, not another conversation.
        hub.register('again', 'b', 'p:cdx', '%3')
        hub.attest('again', fixtures['OTHER'])
        self.assertEqual(resume(), fixtures['OTHER'])
        hub.register('different', 'b', 'p:cdx', '%4')
        hub.attest('different', fixtures['NATIVE'])
        self.assertIsNone(resume())


if __name__ == '__main__':
    unittest.main()
