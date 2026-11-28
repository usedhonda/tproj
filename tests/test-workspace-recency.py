#!/usr/bin/env python3
"""Exercise the GUI's actual recency methods without starting agent sessions."""
from pathlib import Path
import subprocess

root = Path(__file__).resolve().parents[1]
source = (root / 'apps/tproj/Sources/TprojApp/TprojApp.swift').read_text()
model = source.split('struct WorkspaceProject: Identifiable {', 1)[1].split('/// The location-only', 1)[0]
methods = source.split('    func inactiveProjects(order:', 1)[1].split('    var inactiveProjects:', 1)[0]
program = r'''import Foundation
''' + 'struct WorkspaceProject: Identifiable {' + model + r'''
enum WorkspaceProjectOrder { case recent, yaml, name }
struct LiveColumn { var projectPath: String }
final class Probe {
    var workspaceProjects: [WorkspaceProject] = []
    var liveColumns: [LiveColumn] = []
    var statusText = ""
    var saved: [WorkspaceProject] = []
    func persistWorkspaceProjects(_ projects: [WorkspaceProject], createIfMissing: Bool, preserveEnabled: Bool) -> String? {
        precondition(preserveEnabled && !createIfMissing)
        saved = projects
        return nil
    }
    func inactiveProjects(order:''' + methods + r'''
    func close(_ path: String, host: String?) { recordProjectRecency(path: path, host: host) }
}
let p = Probe()
p.workspaceProjects = [
    WorkspaceProject(path: "/active", type: "local", host: "", alias: "active", enabled: true, lastActiveAt: 30),
    WorkspaceProject(path: "/older", type: "local", host: "", alias: "older", enabled: false, lastActiveAt: 10),
    WorkspaceProject(path: "/cache", type: "remote", host: "server", alias: "remote", enabled: false, lastActiveAt: 20, remotePath: "/worktree")
]
p.liveColumns = [LiveColumn(projectPath: "/active")]
precondition(p.inactiveProjects(order: .recent).map(\.alias) == ["remote", "older"])
p.close("/older", host: nil)
precondition(p.inactiveProjects(order: .recent).map(\.alias) == ["older", "remote"])
p.close("/worktree", host: "wrong")
precondition(p.inactiveProjects(order: .recent).first!.alias == "older")
p.close("/worktree", host: "server")
precondition(p.inactiveProjects(order: .recent).first!.alias == "remote")
precondition(p.saved.map(\.enabled) == [true, false, false])
precondition(p.inactiveProjects(order: .yaml).map(\.alias).count == 2)
print("PASS: close/launch recency, remote worktree matching, host isolation, persistence flags and inactive sorting")
'''
result = subprocess.run(['swift', '-'], input=program, text=True, cwd=root, timeout=45)
raise SystemExit(result.returncode)
