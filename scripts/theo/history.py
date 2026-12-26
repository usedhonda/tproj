"""Local work index. Only feed reviewed, anonymized summaries, never raw logs."""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path


def ingest(db, lines):
    with db:
        for line in lines:
            row = json.loads(line)
            if set(row) != {'key', 'day', 'summary', 'wait_ms'}:
                raise ValueError('expected key/day/summary/wait_ms')
            wait = row['wait_ms']
            if wait is not None and (type(wait) is not int or wait < 0):
                raise ValueError('invalid wait')
            if not all(isinstance(row[k], str) and row[k].strip() for k in ('key', 'summary')):
                raise ValueError('empty key or summary')
            values = (row['key'], date.fromisoformat(row['day']).isoformat(), row['summary'], wait)
            previous = db.execute('SELECT * FROM work WHERE key=?', (row['key'],)).fetchone()
            if previous and previous != values:
                raise ValueError('conflicting event key')
            if not previous:
                db.execute('INSERT INTO work VALUES(?,?,?,?)', values)


def commits():
    data = subprocess.check_output(['git', 'log', '--format=%H%x09%cs%x09%s', 'HEAD'], text=True)
    for line in data.splitlines():
        key, day, title = line.split('\t', 2)
        yield json.dumps(dict(key='git/'+key, day=day, summary=title, wait_ms=None))


def search(db, term):
    return db.execute('SELECT key, day, summary FROM work WHERE instr(summary,?) ORDER BY day,key',
                      (term,)).fetchall()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['git', 'import', 'find', 'wait'])
    parser.add_argument('--term', default='')
    args = parser.parse_args()
    os.umask(0o077)
    root = Path('.local/theo')
    root.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(root / 'work.sqlite') as db:
        db.execute('CREATE TABLE IF NOT EXISTS work(key TEXT PRIMARY KEY, day TEXT, summary TEXT, wait_ms INTEGER)')
        if args.action == 'git':
            ingest(db, commits())
        elif args.action == 'import':
            ingest(db, sys.stdin)
        elif args.action == 'find':
            if not args.term:
                parser.error('find requires --term')
            for row in search(db, args.term):
                print(json.dumps(row, ensure_ascii=False))
        else:
            values = [r[0] for r in db.execute(
                'SELECT wait_ms FROM work WHERE wait_ms IS NOT NULL ORDER BY wait_ms')]
            n = len(values)
            print(dict(samples=n, total_ms=sum(values), p50_ms=values[(n-1)//2] if n else None,
                       p95_ms=values[(95*n-1)//100] if n else None))


if __name__ == '__main__':
    main()
