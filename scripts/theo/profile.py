"""Compare repeated subject searches at one frozen HEAD, on macOS."""
import os
import resource
import sqlite3
import statistics
import subprocess
import sys
import time

from history import commits, ingest, search


def sample():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return time.perf_counter(), usage.ru_utime + usage.ru_stime, usage.ru_maxrss


def phase(label, start):
    wall, cpu, peak = sample()
    print(label, 'wall ms, CPU ms, peak MiB', round(1000*(wall-start[0]), 2),
          round(1000*(cpu-start[1]), 2), round(peak/1048576, 2), flush=True)


if len(sys.argv) == 1:
    start = time.perf_counter()
    child = subprocess.Popen([sys.executable, __file__, 'worker'])
    pid, status, usage = os.wait4(child.pid, 0)
    child.returncode = os.waitstatus_to_exitcode(status)
    assert child.returncode == 0
    print('exit', child.returncode, 'wall ms, CPU ms, peak MiB',
          round(1000*(time.perf_counter()-start), 2),
          round(1000*(usage.ru_utime+usage.ru_stime), 2), round(usage.ru_maxrss/1048576, 2))
else:
    start = sample()
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE work(key TEXT PRIMARY KEY, day TEXT, summary TEXT, wait_ms INTEGER)')
    ingest(db, commits())
    phase('load', start)
    start = sample()
    assert search(db, 'lagging WS')
    phase('first', start)
    times = [[], []]
    start = sample()
    for term in ['MSG', 'role', 'cache', 'tmux', 'fix'] * 4:
        t = time.perf_counter()
        direct = subprocess.check_output(['git', 'log', '--format=%H%x09%s', 'HEAD'], text=True)
        expected = sorted('git/'+line.split('\t', 1)[0] for line in direct.splitlines()
                          if term in line.split('\t', 1)[1])
        times[0].append(time.perf_counter()-t)
        t = time.perf_counter()
        actual = sorted(row[0] for row in search(db, term))
        times[1].append(time.perf_counter()-t)
        assert actual == expected
    phase('repeat', start)
    print('median ms', *(round(statistics.median(v)*1000, 3) for v in times))
    start = sample()
    time.sleep(2)
    phase('idle', start)
    start = sample()
    db.close()
    phase('close', start)
