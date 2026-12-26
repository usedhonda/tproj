"""CPU cost of the shipped tmux status line, measured on a private server (macOS).

usage: status_line.py REPO SECONDS [INTERVAL]
A real client is attached and one pane rewrites its title twice a second, as working
agents do. CPU is the server's wait4 total, so every finished job is included.
Compare two checkouts by running both at the same time. Nothing installed is touched.
"""
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

repo, seconds = Path(sys.argv[1]).resolve(), int(sys.argv[2])
home = Path(tempfile.mkdtemp(prefix='tl', dir='/private/tmp'))
try:
    bin_dir, project = home / 'bin', home / 'project'
    bin_dir.mkdir(), (project / '.local').mkdir(parents=True)
    for name in ('tproj-role', 'tproj-role-query'):
        shutil.copy2(repo / 'bin' / name, bin_dir)
    shutil.copy2(Path.home() / 'bin/model-role-router', bin_dir)
    env = dict(HOME=str(home), PATH=f'{bin_dir}:/usr/bin:/bin:/opt/homebrew/bin', TERM='xterm-256color',
               LANG='en_US.UTF-8', TMUX_TMPDIR=str(home), SHELL='/bin/sh')
    # Count runs, and fill bytecode caches before the clock starts.
    (bin_dir / 'counted').write_text('#!/bin/sh\necho x >>"$HOME/runs"\nexec tproj-role "$@"\n')
    (bin_dir / 'counted').chmod(0o755)
    subprocess.run([bin_dir / 'tproj-role', 'assist', '--project', project], env=env, check=True, capture_output=True)
    subprocess.run([bin_dir / 'tproj-role', '--json', '--project', project], env=env, check=True, capture_output=True)
    conf = (repo / 'config/tmux/tmux.conf').read_text().replace('#(tproj-role ', '#(counted ')
    if len(sys.argv) > 3:
        conf = re.sub(r'(?m)^set -g status-interval .*$', 'set -g status-interval ' + sys.argv[3], conf)
    (home / 'conf').write_text(conf)
    (home / 'title').write_text('i=0; while :; do i=$((i+1)); printf "\\033]2;t%s\\007" $i; sleep 0.5; done\n')
    tmux = ['tmux', '-L', 'measure', '-f', str(home / 'conf')]
    server = subprocess.Popen(tmux + ['-D'], env=env, cwd=project, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)
    run = lambda *args: subprocess.run(tmux + list(args), env=env, capture_output=True, text=True, check=True)
    run('new-session', '-d', '-s', 's', '-x', '200', '-y', '50', f'sh {home}/title')
    run('set', '-p', '-t', 's', '@project', str(project))
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe('tmux', tmux + ['attach', '-t', 's'], env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 50, 200, 0, 0))
    screen = bytearray()

    def drain():
        try:
            while True:
                screen.extend(os.read(fd, 65536))
        except OSError:
            pass

    threading.Thread(target=drain, daemon=True).start()
    time.sleep(seconds)
    run('kill-server')
    _, _, usage = os.wait4(server.pid, 0)
    server.returncode = 0
    os.waitpid(pid, 0)
    cpu, runs = usage.ru_utime + usage.ru_stime, len((home / 'runs').read_text().split())
    print(json.dumps(dict(repo=repo.name[:12], runs=runs, cpu_s=round(cpu, 2), ms_per_run=round(1000 * cpu / runs),
                          core_percent=round(100 * cpu / seconds, 1), label_drawn=b'role:assist' in screen)))
finally:
    shutil.rmtree(home, ignore_errors=True)
