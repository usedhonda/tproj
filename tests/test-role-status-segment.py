"""The status segment runs on every tmux redraw: reuse must be cheap and never stale."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROLE = Path(os.environ.get('TPROJ_ROLE_UNDER_TEST',
                           Path(__file__).resolve().parents[1] / 'bin/tproj-role'))


class StatusSegmentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        (self.bin / 'tproj-role').write_bytes(ROLE.read_bytes())
        # tmux supplies clock and project; the helper stands in for both interpreters.
        self.script('tmux', 'case "$*" in *%s*) printf "%s " "$(cat "$HOME/now")";; esac\n'
                            'cat "$HOME/project"; echo\n')
        self.script('model-role-router', 'exit 0\n')
        self.script('date', 'cat "$HOME/now"\n')
        self.script('tproj-role-query', 'echo call >>"$HOME/calls"\n'
                                        'mkdir -p "$HOME/.cache/tproj-role-query"\n'
                                        'cat "$HOME/answer"; exit "$(cat "$HOME/code")"\n')
        self.state(now='1000', project='/fixture/a b%2Fc', answer='{"mode":"assist","lead":"cc"}', code='0')

    def script(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(0o755)

    def state(self, **values):
        for name, value in values.items():
            (self.root / name).write_text(value)

    def role(self, *args):
        result = subprocess.run(['bash', str(self.bin / 'tproj-role'), *args], capture_output=True, text=True,
                                cwd=self.root, env=dict(HOME=str(self.root), PATH=f'{self.bin}:/usr/bin:/bin'))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def segment(self):
        return self.role('--status-segment')

    def calls(self):
        return (self.root / 'calls').read_text().count('call')

    def test_label_is_reused_then_refreshed(self):
        self.assertEqual(self.segment(), ' role:assist·cc')
        self.state(now='1014', answer='{"mode":"solo"}')
        self.assertEqual(self.segment(), ' role:assist·cc')
        self.assertEqual(self.calls(), 1)
        self.state(now='1015')
        self.assertEqual(self.segment(), ' role:solo')
        self.assertEqual(self.calls(), 2)

    def test_empty_collab_label_is_reused_too(self):
        self.state(answer='{"mode":"collab","lead":"cc"}')
        self.assertEqual([self.segment(), self.segment()], ['', ''])
        self.assertEqual(self.calls(), 1)

    def test_projects_never_share_a_label(self):
        self.segment()
        self.state(project='/fixture/a b/c', answer='{"mode":"solo"}')
        self.assertEqual(self.segment(), ' role:solo')

    def test_failure_is_blank_and_not_kept(self):
        self.state(code='75')
        self.assertEqual(self.segment(), '')
        self.state(code='0')
        self.assertEqual(self.segment(), ' role:assist·cc')

    def test_declaration_is_not_hidden_by_an_earlier_answer(self):
        self.segment()
        self.role('solo')
        # The helper may answer from its own three-second cache once more.
        self.state(now='1003')
        self.assertEqual(self.segment(), ' role:assist·cc')
        self.state(now='1004', answer='{"mode":"solo"}')
        self.assertEqual(self.segment(), ' role:solo')

    def test_unusable_record_or_clock_step_is_ignored(self):
        self.segment()
        record = next((self.root / '.cache/tproj-role-query').glob('segment-*'))
        for text in ('', 'x\n role:solo\n', '1001\n role:solo\n'):
            record.write_text(text)
            self.assertEqual(self.segment(), ' role:assist·cc')

    def test_without_a_tmux_clock_nothing_is_reused(self):
        self.script('tmux', 'exit 1\n')
        self.assertEqual([self.segment(), self.segment()], [' role:assist·cc'] * 2)
        self.assertEqual(self.calls(), 2)


if __name__ == '__main__':
    unittest.main()
