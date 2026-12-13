"""Observe the native thread acknowledged on one private Codex TUI connection."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http import HTTPStatus

try:
    from .identity import IdentityError, _canonical, _NATIVE_THREAD_ID, _process_info, peer_credentials
    from .native_queue import QueueError, _response, private_socket, queue_client
except ImportError:
    from identity import IdentityError, _canonical, _NATIVE_THREAD_ID, _process_info, peer_credentials
    from native_queue import QueueError, _response, private_socket, queue_client


class Binding:
    """Invalidate before forwarding an operation that can replace the active thread."""

    def __init__(self):
        self.current = None
        self.pending = None
        self.previous = None
        self.pending_thread = None
        self.pending_temporary = False
        self.lock = threading.Lock()

    def request(self, value):
        method = value.get('method')
        params = value.get('params')
        thread_id = params.get('threadId') if isinstance(params, dict) else None
        with self.lock:
            if method in ('thread/start', 'thread/resume', 'thread/fork'):
                self.previous = self.current if self.pending is None else None
                self.current = None
                self.pending = value.get('id')
                self.pending_thread = thread_id
                prefix = 'temporary-structured-'
                self.pending_temporary = (method == 'thread/start' and isinstance(params, dict)
                                          and params.get('ephemeral') is True
                                          and isinstance(self.pending, str) and self.pending.startswith(prefix)
                                          and bool(_NATIVE_THREAD_ID.fullmatch(self.pending[len(prefix):])))
            elif method == 'thread/unsubscribe':
                if self.current and self.current['thread_id'] == thread_id:
                    self.current = None
                if self.previous and self.previous['thread_id'] == thread_id:
                    self.previous = None
                if thread_id is None or self.pending_thread == thread_id:
                    self._clear()

    def response(self, value):
        with self.lock:
            if self.pending is None or value.get('id') != self.pending or 'method' in value:
                return
            self.pending = None
            self.pending_thread = None
            temporary, self.pending_temporary = self.pending_temporary, False
            previous, self.previous = self.previous, None
            error = value.get('error')
            if isinstance(error, dict) and error.get('code') == -32602 and 'result' not in value:
                # Invalid params rejects the operation before opening another
                # thread. Unknown outcomes must wait for a new successful open.
                self.current = previous
                return
            result = value.get('result')
            thread = result.get('thread') if isinstance(result, dict) else None
            if (isinstance(thread, dict) and 'error' not in value
                    and isinstance(thread.get('id'), str) and _NATIVE_THREAD_ID.fullmatch(thread['id'])
                    and isinstance(thread.get('cwd'), str) and Path(thread['cwd']).is_absolute()):
                if not temporary and thread.get('ephemeral') is not True:
                    self.current = {'thread_id': thread['id'], 'cwd': thread['cwd']}
                elif (temporary and thread.get('ephemeral') is True and previous
                        and previous['thread_id'] != thread['id']):
                    # The TUI opens an auxiliary thread for structured work
                    # (e.g. title generation), then unsubscribes from it.
                    self.current = previous

    def clear(self):
        with self.lock:
            self._clear()

    def _clear(self):
        self.current = self.pending = self.previous = self.pending_thread = None
        self.pending_temporary = False


def relay_path(command):
    """A launch argument can require proof; it cannot establish it."""
    try:
        argv = shlex.split(command)
        if Path(argv[0]).name == 'codex':
            uri = argv[argv.index('--remote') + 1]
            if uri.startswith('unix:///tmp/tproj-tui-'):
                return Path(uri.removeprefix('unix://'))
    except (IndexError, ValueError):
        return None


def observe(endpoint, path, *, inspect_process=_process_info):
    """Ask only the owner-private relay launched with this live TUI."""
    try:
        target = private_socket(path)
    except QueueError:
        return None
    directory = path.parent.lstat()
    if directory.st_uid != os.getuid() or not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o077:
        return None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(0.5)
        connection.connect(target)
        pid, uid = peer_credentials(connection)
        relay = inspect_process(pid)
        if (uid != os.getuid() or relay['uid'] != uid
                or Path(__file__).resolve() not in map(Path, shlex.split(relay['command'])[:2])
                or relay['ppid'] != int(endpoint['pid'])):
            return None
        connection.sendall(b'GET /tproj-binding HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n')
        with connection.makefile('rb') as result:
            reply = result.read(8193)
    if len(reply) > 8192 or not reply.startswith(b'HTTP/1.1 200 '):
        return None
    value = json.loads(reply.split(b'\r\n\r\n', 1)[1])
    if (not isinstance(value, dict) or value.get('pid') != int(endpoint['pid'])
            or not value.get('cwd') or _canonical(value['cwd']) != _canonical(endpoint['project_path'])
            or not isinstance(value.get('thread_id'), str) or not _NATIVE_THREAD_ID.fullmatch(value['thread_id'])):
        return None
    return value['thread_id']


def relay(upstream, directory, parent):
    os.umask(0o077)
    unix_connect = queue_client()
    from websockets.sync.server import unix_serve

    active = threading.Lock()
    binding = Binding()

    def process_request(connection, request):
        pid, uid = peer_credentials(connection.socket)
        if uid != os.getuid():
            return connection.respond(HTTPStatus.FORBIDDEN, 'Forbidden')
        if request.path == '/tproj-binding':
            with binding.lock:
                result = dict(binding.current, pid=parent) if binding.current else {}
            return connection.respond(HTTPStatus.OK, json.dumps(result))
        if pid != parent:
            return connection.respond(HTTPStatus.FORBIDDEN, 'Forbidden')
        return None

    def handle(client):
        if not active.acquire(blocking=False):
            return
        try:
            with unix_connect(private_socket(upstream), uri='ws://localhost', open_timeout=3,
                              close_timeout=1, max_size=None) as server:
                def forward(source, destination, observe_frame):
                    try:
                        for frame in source:
                            try:
                                value = json.loads(frame)
                            except (ValueError, UnicodeError):
                                value = None
                            if isinstance(value, dict):
                                observe_frame(value)
                            destination.send(frame)
                    finally:
                        binding.clear()
                        destination.close()

                outbound = threading.Thread(target=forward, args=(client, server, binding.request), daemon=True)
                outbound.start()
                try:
                    forward(server, client, binding.response)
                finally:
                    outbound.join(2)
        finally:
            binding.clear()
            active.release()

    path = directory / 'rpc'
    try:
        with unix_serve(handle, str(path), process_request=process_request, max_size=None,
                        close_timeout=1) as listener:
            worker = threading.Thread(target=listener.serve_forever, daemon=True)
            worker.start()
            while os.getppid() == parent:
                time.sleep(1)
            listener.shutdown()
    finally:
        path.unlink(missing_ok=True)
        directory.rmdir()


_STOCK_RESUME_POLICY = ('-s', 'danger-full-access', '-a', 'never', '--search')
CLIENT_CONFIG = Path.home() / '.config/tproj/msg-client.json'


def verified_thread(cwd):
    """Ask the owner Host which verified conversation this project pane reopens."""
    try:
        socket_path = json.loads(CLIENT_CONFIG.read_text(encoding='utf-8'))['socket']
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(3)
            connection.connect(socket_path)
            connection.sendall((json.dumps({'op': 'recipient_resume', 'path': str(cwd)}) + '\n').encode())
            with connection.makefile('rb') as stream:
                reply = json.loads(stream.readline(65536))
        if not isinstance(reply, dict) or not reply.get('ok'):
            raise ValueError('resume unavailable')
        thread = reply['result']['native_id']
    except (OSError, ValueError, KeyError, TypeError):
        print('tproj MSG: resume lookup unavailable. Choose a conversation.', file=sys.stderr)
        return None
    return thread if isinstance(thread, str) and _NATIVE_THREAD_ID.fullmatch(thread) else None


def managed_args(args, connection, *, until=float("inf")):
    """Remove only the stock overrides when they duplicate daemon policy."""
    thread = list(args[1:2]) if len(args) > 1 and _NATIVE_THREAD_ID.fullmatch(args[1]) else []
    if tuple(args) != ('resume', *thread, *_STOCK_RESUME_POLICY):
        if any(arg.split('=', 1)[0] in (
                '--sandbox', '--ask-for-approval', '--permissions', '--permission-profile',
                '--full-auto', '--dangerously-bypass-approvals-and-sandbox', '--yolo',
                '--config', '--profile') or arg.startswith(('-s', '-a', '-c', '-p')) for arg in args):
            raise ValueError('explicit Codex settings require ordinary launch')
        return args

    deadline = min(until, time.monotonic() + 3)

    def read(number, method, params):
        connection.send(json.dumps({'id': number, 'method': method, 'params': params}))
        for _ in range(64):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            reply = _response(json.loads(connection.recv(timeout=remaining)), number)
            if reply is not None:
                return reply.get('result')
        raise QueueError('policy_read_unavailable')

    if not isinstance(read(1, 'initialize', {'clientInfo': {
            'name': 'tproj-tui-policy', 'version': '1'}}), dict):
        raise QueueError('policy_read_unavailable')
    connection.send('{"method":"initialized"}')
    result = read(2, 'config/read', {'cwd': str(Path.cwd().resolve()), 'includeLayers': False})
    config = result.get('config') if isinstance(result, dict) else None
    if (not isinstance(config, dict) or config.get('sandbox_mode') != 'danger-full-access'
            or config.get('approval_policy') != 'never'
            or any(config.get(key) is not None for key in ('default_permissions', 'permissions', 'permission_profile'))):
        raise ValueError('managed Codex daemon policy is not equivalent')
    return ['resume', *thread, '--search']


def launch(argv):
    """Use the existing Codex daemon when supported; ordinary CLI remains optional."""
    # Older stock launchers may still be installed. Their newest-session default
    # can pick a background thread, so never let it choose the conversation.
    if tuple(argv[1:]) in (('resume', '--last'), ('resume', '--last', *_STOCK_RESUME_POLICY)):
        argv = [*argv[:2], *argv[3:]]
    # A stock resume reopens the owner-verified MSG conversation by ID; without
    # one (new project, Host unavailable) the project-scoped picker opens.
    if tuple(argv[1:]) in (('resume',), ('resume', *_STOCK_RESUME_POLICY)):
        thread = verified_thread(Path.cwd())
        if thread:
            argv = [argv[0], 'resume', thread, *argv[2:]]
    if any(arg in ('--remote', '--no-daemon') or arg.startswith('--remote=') for arg in argv[1:]):
        return os.execvp(argv[0], argv)
    until = time.monotonic() + 15
    for attempt in range(3):
        stage = 'version_probe'
        try:
            version = json.loads(subprocess.check_output([argv[0], 'app-server', 'daemon', 'version'],
                                 stderr=subprocess.DEVNULL, timeout=min(3, until - time.monotonic())))
            upstream = version['socketPath']
            executable = Path(version['managedCodexPath'])
            stage = 'daemon_version'
            if (not version['cliVersion'] or version['cliVersion'] != version['managedCodexVersion']
                    or not executable.is_absolute() or executable.name != 'codex'
                    or not os.access(executable, os.X_OK)):
                break
            stage = 'dependency'
            unix_connect = queue_client()
            from websockets.exceptions import WebSocketException
            stage = 'daemon_connection'
            try:
                with unix_connect(private_socket(upstream), uri='ws://localhost',
                                  open_timeout=min(1, until - time.monotonic()),
                                  close_timeout=.1, max_size=262144) as connection:
                    stage = 'policy_check'
                    args = managed_args(argv[1:], connection, until=until)
            except WebSocketException as exc:
                raise QueueError('transport_unavailable') from exc
            stage = 'relay_start'
            if time.monotonic() >= until:
                break
            path = _start_relay(upstream, until)
        except (ValueError, KeyError, TypeError, ImportError, PermissionError):
            break
        except (OSError, QueueError, subprocess.SubprocessError) as exc:
            if isinstance(exc, QueueError) and exc.code not in (
                    'socket_unavailable', 'transport_unavailable', 'policy_read_unavailable'):
                break
            if attempt == 2 or until - time.monotonic() < .5:
                break
            time.sleep(.2 * (attempt + 1))
            continue
        return os.execvp(str(executable), [str(executable), *args, '--remote', 'unix://' + str(path)])
    print(f'tproj MSG: {stage} failed. Starting ordinary Codex. Check tproj-msg-check.', file=sys.stderr)
    return os.execvp(argv[0], argv)


def _start_relay(upstream, until):
    directory = Path(tempfile.mkdtemp(prefix='tproj-tui-', dir='/tmp'))
    path = directory / 'rpc'
    child = None
    try:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'relay',
                                  upstream, str(directory), str(os.getpid())],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = min(until, time.monotonic() + 3)
        while child.poll() is None and time.monotonic() < deadline:
            if path.is_socket():
                return path
            time.sleep(.04)
        raise TimeoutError('relay unavailable')
    except BaseException:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        path.unlink(missing_ok=True)
        try:
            directory.rmdir()
        except FileNotFoundError:
            pass
        raise


if __name__ == '__main__':
    if sys.argv[1] == 'relay':
        relay(sys.argv[2], Path(sys.argv[3]), int(sys.argv[4]))
    elif sys.argv[1] == 'launch':
        launch(sys.argv[2:])
