"""Aggregate sanitized Actions jobs TSVs (one file per run)."""
import csv
from collections import defaultdict
from datetime import datetime
from math import ceil
from pathlib import Path
import sys

groups = defaultdict(list)
runs = set()
for path in Path(sys.argv[1]).glob('*.jobs'):
    for run, attempt, created, started, ended, result, label, name in csv.reader(
            path.read_text().splitlines(), delimiter='\t'):
        runs.add(run)
        a, b, c = [datetime.fromisoformat(t.replace('Z', '+00:00'))
                   for t in (created, started, ended)]
        assert a <= b <= c and attempt == '1'
        for key in ['all', name, label, created[:7], result]:
            groups[key].append(((b-a).total_seconds(), (c-b).total_seconds()))
print('runs', len(runs))
for key, values in sorted(groups.items()):
    wait, duration = map(sorted, zip(*values))
    n = len(values)
    print(key, n, 'wait/exec seconds (sum,p50,p95)',
          *[(sum(v), v[ceil(n*.5)-1], v[ceil(n*.95)-1]) for v in (wait, duration)],
          'rounded minutes', sum(ceil(v/60) for v in duration))
