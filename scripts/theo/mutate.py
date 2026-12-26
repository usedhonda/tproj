"""Run isolated role broker mutations against the existing suite."""
from pathlib import Path
import subprocess
import sys
import tempfile

source = Path('bin/tproj-role-query').read_text()
suite = Path('tests/test-role-query.py')
cases = [
    ('baseline', '', ''),
    ('invalid', 'not valid_response(json.loads(out))', 'False'),
    ('cache', 'not valid_response(json.loads(saved[\'stdout\']))', 'False'),
    ('stale', 'return saved[\'code\']', 'return 0'),
    ('mode', "('auto', 'collab', 'assist', 'solo')", "('solo',)"),
]
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    (root / 'bin').mkdir()
    (root / 'tests').mkdir()
    (root / suite).write_bytes(suite.read_bytes())
    for label, old, new in cases:
        assert not old or source.count(old) == 1
        (root / 'bin/tproj-role-query').write_text(source.replace(old, new))
        run = subprocess.run([sys.executable, str(root / suite)], capture_output=True, text=True)
        print(label, run.returncode, flush=True)
        if run.returncode:
            print(run.stderr, flush=True)
            if not old or 'AssertionError' not in run.stderr or 'ERROR:' in run.stderr:
                sys.exit(1)
        elif old:
            sys.exit(f'survived: {label}')
