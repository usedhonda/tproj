#!/usr/bin/env python3
"""Regression: pinned SwiftTerm must not collapse every copied selection."""
from pathlib import Path
import importlib.util
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('backport', root / 'apps/tproj/patch-swiftterm-selection.py')
backport = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backport)


def check_method(method):
    code = '''import Foundation
struct Position {
    var col: Int
    enum Order { case before, after, equal }
    static func compare(_ a: Position, _ b: Position) -> Order {
        a.col < b.col ? .before : (a.col > b.col ? .after : .equal)
    }
}
struct Buffer {
    func getText(start: Position, end: Position) -> String {
        String("COPY-CHECK".dropFirst(start.col).prefix(max(0, end.col - start.col)))
    }
}
struct Selection {
    var start: Position
    var end: Position
    let terminal = Buffer()
''' + method + '''
}
for (start, end) in [(0, 4), (4, 0)] {
    let selected = Selection(start: Position(col: start), end: Position(col: end)).getSelectedText()
    if selected != "COPY" { exit(1) }
}
'''
    return subprocess.run(['swift', '-'], input=code, text=True, capture_output=True, timeout=30)


source = (root / 'apps/tproj/.build/checkouts/SwiftTerm/Sources/SwiftTerm/SelectionService.swift').read_text()
method = '    public func getSelectedText () -> String {' + source.split('    public func getSelectedText () -> String {', 1)[1].split('\n    public var debugDescription:', 1)[0]
with tempfile.TemporaryDirectory(prefix='tproj-selection-') as d:
    p = Path(d) / 'SelectionService.swift'
    original = method.replace(backport.FIXED, backport.BROKEN)
    assert check_method(original).returncode != 0, 'regression fixture no longer detects empty copies'
    p.write_text(original)
    backport.apply(p)
    fixed = p.read_text()
    result = check_method(fixed)
    assert result.returncode == 0, result.stderr
    backport.apply(p)
    assert p.read_text() == fixed, 'patch must be idempotent'
    p.write_text('unexpected source')
    try:
        backport.apply(p)
    except ValueError:
        assert p.read_text() == 'unexpected source'
    else:
        raise AssertionError('unknown source must not be overwritten')
print('PASS: original copy regression reproduced; forward/reverse selections fixed; safe idempotent backport')
