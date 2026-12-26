"""macOS process accounting for the real role helper with a controlled router."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

with tempfile.TemporaryDirectory() as home:
    root = Path(home)
    router = root / 'router'
    router.write_text("""#!/bin/sh
echo call >> "$HOME/calls"
if test -f "$HOME/delay"; then sleep 1; fi
echo '{"mode":"assist"}'
""")
    router.chmod(0o700)
    for label, count in [('cold', 1), ('cached', 5), ('waiting', 1)]:
        if label == 'waiting':
            (root / 'delay').touch()
        for _ in range(count):
            start = time.monotonic()
            with tempfile.TemporaryFile() as output:
                process = subprocess.Popen(
                    [sys.executable, 'bin/tproj-role-query', '--router', str(router),
                     '--project', '/slow' if label == 'waiting' else '/normal'],
                    env=dict(os.environ, HOME=home), stdout=output)
                pid, status, usage = os.wait4(process.pid, 0)
                process.returncode = os.waitstatus_to_exitcode(status)
                elapsed = time.monotonic() - start
                output.seek(0)
                assert process.returncode == 0 and json.load(output) == {'mode': 'assist'}
                print(label, 'wall ms, CPU ms, peak MiB', round(elapsed*1000, 2),
                      round((usage.ru_utime+usage.ru_stime)*1000, 2), round(usage.ru_maxrss/1048576, 2))
    assert (root / 'calls').read_text().splitlines() == ['call', 'call']
