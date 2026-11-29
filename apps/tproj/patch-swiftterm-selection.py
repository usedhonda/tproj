#!/usr/bin/env python3
"""Backport upstream 87b8f6d4's selection fix to the pinned forkpty release."""
from pathlib import Path
import sys
import os
import tempfile

BROKEN = '''        let min = if Position.compare(start, end) == .before {
            start
        } else {
            end
        }
        let max = if Position.compare(start, end) == .after {
            end
        } else {
            start
        }'''
FIXED = '''        let (min, max) = if Position.compare(start, end) == .before {
            (start, end)
        } else {
            (end, start)
        }'''


def apply(path: Path) -> None:
    source = path.read_text()
    if source.count(FIXED) == 1 and BROKEN not in source:
        return
    if source.count(BROKEN) != 1:
        raise ValueError('SwiftTerm selection source changed; review the pinned backport')
    # SwiftPM marks checkout files read-only; replace in the writable checkout
    # directory and retain the original mode rather than changing permissions.
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(source.replace(BROKEN, FIXED))
            handle.flush()
            os.chmod(temporary, path.stat().st_mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


if __name__ == '__main__':
    target = Path(__file__).resolve().parent / '.build/checkouts/SwiftTerm/Sources/SwiftTerm/SelectionService.swift'
    try:
        apply(target)
    except (OSError, ValueError) as error:
        print(f'SwiftTerm selection backport: {error}', file=sys.stderr)
        sys.exit(1)
