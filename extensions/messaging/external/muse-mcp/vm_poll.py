#!/usr/bin/env python3
"""One metadata-only detection pass. State is notification bookkeeping, not a mailbox."""
from __future__ import annotations
import argparse
import asyncio
import json
from pathlib import Path
import sys
import time
from vm_client import invoke, load_config

ACTIVE = frozenset(('accepted', 'queued', 'adapter_received', 'dispatching', 'uncertain'))
STALL_AFTER = 180


def _hint(row):
    return {k: row[k] for k in ('message_id', 'thread_id', 'sender_address', 'in_reply_to') if k in row}


def decide(state, result, now):
    state = dict(state)
    recovered = state.pop('error_notified', False)
    rows = result.get('pending', [])
    cursor = int(state.get('cursor', 0))
    active = state.get('active')
    if active:
        row = next((x for x in rows if x.get('message_id') == active['message_id']), None)
        if row is not None and row.get('state') in ACTIVE and row.get('expires_at', now + 1) > now:
            last_recovery = active.get('recovery_notified_at')
            if recovered and (last_recovery is None or now - last_recovery >= STALL_AFTER):
                state['active'] = dict(active, recovery_notified_at=now, notified_at=now, last_hint_at=now)
            elif now - active['notified_at'] >= STALL_AFTER and not active.get('stalled_notified'):
                state['active'] = dict(active, stalled_notified=True, last_hint_at=now)
            else:
                # Keep the cursor behind the oldest unfinished message. Give
                # subsequent rows a bounded wake even when that ID never clears.
                if (active.get('stalled_notified')
                        and now - active.get('last_hint_at', active['notified_at']) >= STALL_AFTER):
                    after = active.get('hint_sequence', active['sequence'])
                    for later in rows:
                        if (int(later['sequence']) > int(after) and later.get('state') in ACTIVE
                                and later.get('expires_at', now + 1) > now):
                            state['active'] = dict(active, hint_sequence=later['sequence'], last_hint_at=now)
                            return dict(decision='wake', reason='tproj-message',
                                        payload=_hint(later), state=state)
                return dict(decision='silent', reason='awaiting-consumption', state=state)
            return dict(decision='wake', reason='tproj-consumer-stalled',
                        payload={'message_id': active['message_id'], 'action': 'inspect_existing_work_not_resend'}, state=state)
        cursor = max(cursor, int(active['sequence']))
        state.pop('active', None)
        if 'hint_sequence' in active:
            state['hint_sequence'] = active['hint_sequence']
    for row in rows:
        if int(row['sequence']) <= cursor:
            continue
        if row.get('state') not in ACTIVE or row.get('expires_at', now + 1) <= now:
            cursor = int(row['sequence']); continue
        state['cursor'] = cursor
        state['active'] = {'message_id': row['message_id'], 'sequence': row['sequence'], 'notified_at': now}
        hinted = state.pop('hint_sequence', 0)
        if int(row['sequence']) <= int(hinted):
            state['active']['hint_sequence'] = hinted
            return dict(decision='silent', reason='awaiting-consumption', state=state)
        return dict(decision='wake', reason='tproj-message', payload=_hint(row), state=state)
    state.pop('hint_sequence', None)
    state['cursor'] = max(cursor, int(result.get('next_cursor', cursor)))
    return dict(decision='silent', reason='no-new-message', state=state)


def detect(config, state, now=None):
    now = time.time() if now is None else now
    try:
        result = asyncio.run(invoke(load_config(config), 'tproj_inbox', {
            'cursor': int(state.get('cursor', 0)), 'limit': 100, 'metadata_only': True}))
        if result.get('isError'):
            raise ValueError('tool failure')
        value = result.get('structuredContent')
        if not isinstance(value, dict) or value.get('metadata_only') is not True:
            raise ValueError('metadata capability required')
        return decide(state, value, now)
    except (Exception, BaseExceptionGroup):
        failed = dict(state, error_notified=True)
        return dict(decision='silent' if state.get('error_notified') else 'wake',
                    reason='tproj-connection-unavailable', payload={'action': 'diagnose_no_replay'}, state=failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    state = json.load(sys.stdin)
    if not isinstance(state, dict):
        raise ValueError('state object required')
    print(json.dumps(detect(args.config, state)))


if __name__ == '__main__':
    main()
