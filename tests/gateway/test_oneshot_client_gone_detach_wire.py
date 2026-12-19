"""A killed one-shot client must not kill its turn (P1, GO Wilson 19/12).

Real gateway process, real websocket client, real model wire (loopback peer): the client is
``kill -9``'d while the turn waits for its model, and the turn must finish anyway — the file its
tool wrote stays, its end reason is not ``interrupted_*``, and a fresh connection reads the result
back through ``prompt.receipt``. The counter-test proves an explicit ``session.interrupt`` still
stops the same turn.
"""
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from websockets.asyncio.client import connect

from tests.fixtures.child_env import hermes_child_env
from tests.gateway.test_normal_runtime_boot import control


class _ToolWriteThenBlockPeer(BaseHTTPRequestHandler):
    """First model call: a ``write_file`` tool call. Second (after the tool result): blocks, then commits."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps({'data': [{'id': 'local-wire-stub', 'object': 'model'}]}).encode())

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = request.get('messages', [])
        self.server.requests.append(messages)
        wrote = any(message.get('role') == 'tool' for message in messages)
        base = {'id': 'chatcmpl-local', 'model': 'local-wire-stub', 'created': 1}
        if wrote:
            self.server.blocked.set()
            self.server.release.wait(60)  # the client dies here; the fixture model only resumes after
            message, finish = {'role': 'assistant', 'content': self.server.final_text}, 'stop'
        else:
            call = {'index': 0, 'id': 'p1-write', 'type': 'function', 'function': {
                'name': 'write_file',
                'arguments': json.dumps({'path': str(self.server.file_path), 'content': 'P1_FILE_WRITTEN'})}}
            message, finish = {'role': 'assistant', 'content': None, 'tool_calls': [call]}, 'tool_calls'
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream' if request.get('stream') else 'application/json')
        self.end_headers()
        if request.get('stream'):
            for delta, stop in [(message, None), ({}, finish)]:
                chunk = {**base, 'object': 'chat.completion.chunk',
                         'choices': [{'index': 0, 'delta': delta, 'finish_reason': stop}]}
                self.wfile.write(('data: ' + json.dumps(chunk) + '\n\n').encode())
            self.wfile.write(b'data: [DONE]\n\n')
        else:
            self.wfile.write(json.dumps({**base, 'object': 'chat.completion', 'choices': [
                {'index': 0, 'message': message, 'finish_reason': finish}]}).encode())
        self.wfile.flush()


@pytest.fixture
def peer(tmp_path):
    server = ThreadingHTTPServer(('127.0.0.1', 0), _ToolWriteThenBlockPeer)
    server.requests, server.blocked, server.release = [], threading.Event(), threading.Event()
    server.file_path = tmp_path / 'work' / 'p1-written.txt'
    (tmp_path / 'work').mkdir()
    server.final_text = 'P1_TURN_COMPLETED'
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _runtime_python():
    """The interpreter that can actually boot ``gateway.run``: pytest's own venv may lack aiohttp.

    Set ``HERMES_TEST_RUNTIME_PYTHON`` to the runtime's venv python when the pytest interpreter is
    the repo's slim one (the repo's home-io guard forbids scanning the real Hermes home here)."""
    candidates = [os.environ.get('HERMES_TEST_RUNTIME_PYTHON'), sys.executable]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            probe = subprocess.run([candidate, '-c', 'import aiohttp, fastapi, websockets, uvicorn'],
                                   capture_output=True, cwd='/')
        except OSError:
            continue
        if probe.returncode == 0:
            return candidate
    raise AssertionError('no interpreter with aiohttp/fastapi/websockets/uvicorn found')


@pytest.fixture
def daemon(tmp_path, peer):
    """An ordinary isolated ``gateway.run`` process: ``(home, descriptor, env, root, log_path)``."""
    home = tmp_path / 'state'
    home.mkdir(mode=0o700)
    user = tmp_path / 'user'
    user.mkdir()
    root = Path(__file__).resolve().parents[2]
    model_url = f'http://127.0.0.1:{peer.server_port}/v1'
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False},
        'approvals': {'mode': 'off'},
        'model': {'provider': 'custom', 'default': 'local-wire-stub', 'base_url': model_url},
        'auxiliary': {'title_generation': {'enabled': False}},
        'model_catalog': {'enabled': False},
        'models_dev': {'url': model_url.removesuffix('/v1') + '/models-dev-offline'},
    }))
    env = hermes_child_env(('PATH', 'LANG', 'TZ'))
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               PYTHONUNBUFFERED='1', OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=model_url,
               HERMES_ACP_SKIP_CONFIGURED_MCP='1')
    log_path = tmp_path / 'gateway.log'
    interpreter = _runtime_python()
    with log_path.open('w') as log:
        process = subprocess.Popen([interpreter, '-m', 'gateway.run'], cwd=root, env=env,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 60
            descriptor = {}
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    descriptor = control(home, 'identify')
                    if descriptor.get('state') == 'ready':
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(.1)
            assert descriptor.get('state') == 'ready', log_path.read_text()[-4000:]
            yield home, descriptor, env, root, log_path
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def _ws_url(descriptor):
    return descriptor['api_origin'].replace('http:', 'ws:') + '/api/ws'


def _protocols(home, descriptor):
    grant = control(home, 'session-ticket', {
        'profile_id': str(home.resolve()), 'instance_id': descriptor['instance_id'], 'purpose': 'interactive'})
    return ['hermes-gateway-v1', 'hermes-gateway-ticket.' + grant['ticket']]


CLIENT = r'''
import asyncio, json, sys
from websockets.asyncio.client import connect
from hermes_cli.gateway_client import GatewayClient

async def main():
    url, home, profile, instance, cwd, prompt = sys.argv[1:7]
    from tests.gateway.test_normal_runtime_boot import control
    from pathlib import Path
    grant = control(Path(home), "session-ticket", {"profile_id": profile, "instance_id": instance,
                                                  "purpose": "interactive"})
    async with connect(url, subprotocols=["hermes-gateway-v1", "hermes-gateway-ticket." + grant["ticket"]]) as ws:
        async with GatewayClient(ws) as client:
            created = await client.rpc("session.create", request_id="p1-oneshot", source="oneshot", cwd=cwd)
            admitted = await client.rpc("prompt.submit", session_id=created["session_id"],
                                        input_id="p1-input", text=prompt)
            print(json.dumps({"session_id": created["session_id"],
                              "admission_id": admitted["admission_id"]}), flush=True)
            while True:
                await asyncio.sleep(60)

asyncio.run(main())
'''


def _spawn_client(daemon, work, prompt):
    home, descriptor, env, root, _ = daemon
    script = root / 'p1-client.py'
    script.write_text(CLIENT)
    return subprocess.Popen([sys.executable, str(script), _ws_url(descriptor), str(home), str(home.resolve()),
                             descriptor['instance_id'], str(work), prompt],
                            cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)


def _await_line(process, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = process.stdout.readline()
        if line:
            return json.loads(line)
        assert process.poll() is None, 'client exited before admitting its prompt'
        time.sleep(.05)
    raise AssertionError('client never admitted its prompt')


async def _rpc(ws, method, **params):
    await ws.send(json.dumps({'jsonrpc': '2.0', 'id': method, 'method': method, 'params': params}))
    while True:
        frame = json.loads(await asyncio.wait_for(ws.recv(), 60))
        if frame.get('id') == method:
            return frame


def _gateway_logs(home):
    logs = [path for path in (home / 'logs').glob('*.log*') if path.is_file()]
    return [path.read_text(errors='replace') for path in logs]


@pytest.mark.platforms('linux')
@pytest.mark.asyncio
async def test_killed_oneshot_client_leaves_the_turn_and_its_result(daemon, peer, tmp_path):
    """kill -9 the one-shot client during the model call: file stays, end reason is not interrupted_*, receipt reads."""
    client = _spawn_client(daemon, tmp_path / 'work', 'P1: write the file, then answer')
    home, descriptor, env, root, log_path = daemon
    admitted = _await_line(client)
    assert peer.blocked.wait(90), 'model call never reached'
    deadline = time.monotonic() + 30
    while not peer.file_path.exists() and time.monotonic() < deadline:
        time.sleep(.05)
    assert peer.file_path.exists(), 'the tool wrote no file before the client died'

    os.kill(client.pid, signal.SIGKILL)  # killed client: no Stop, no end_reason
    client.wait(timeout=10)

    peer.release.set()  # the model answers the turn nobody is watching
    texts = []
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        texts = _gateway_logs(home)
        if any(peer.final_text in text for text in texts):
            break
        await asyncio.sleep(.2)

    assert peer.file_path.read_text() == 'P1_FILE_WRITTEN'  # (i) the file stays
    log = log_path.read_text(errors='replace') + '\n'.join(texts)
    assert 'client_gone' in log and 'action=detach' in log, log[-4000:]
    ended = [line for line in log.splitlines() if 'Turn ended: reason=' in line]
    assert ended, log[-4000:]
    assert not any('interrupted' in line for line in ended), ended  # (ii) not interrupted_*

    # (iii) a fresh connection reads the committed result back through prompt.receipt.
    async with connect(_ws_url(descriptor), subprotocols=_protocols(home, descriptor)) as ws:
        await _rpc(ws, 'session.resume', session_id=admitted['session_id'])
        deadline = time.monotonic() + 60
        while True:
            frame = await _rpc(ws, 'prompt.receipt', session_id=admitted['session_id'],
                               admission_id=admitted['admission_id'], include_result=True)
            receipt = frame.get('result') or {}
            if receipt.get('status') == 'terminal':
                break
            assert time.monotonic() < deadline, receipt
            await asyncio.sleep(.2)
        assert receipt.get('outcome') == 'completed', receipt
        assert peer.final_text in json.dumps(receipt), receipt
    print('P1_DETACH=' + json.dumps({'receipt': receipt.get('status'), 'ended': ended,
                                     'file': str(peer.file_path)}))


@pytest.mark.platforms('linux')
@pytest.mark.asyncio
async def test_explicit_session_interrupt_still_stops_the_oneshot_turn(daemon, peer, tmp_path):
    """Counter-test: a Stop the person sends (``session.interrupt``) still ends the running turn."""
    client = _spawn_client(daemon, tmp_path / 'work', 'P1: write the file, then answer')
    home, descriptor, env, root, log_path = daemon
    admitted = _await_line(client)
    assert peer.blocked.wait(90), 'model call never reached'

    async with connect(_ws_url(descriptor), subprotocols=_protocols(home, descriptor)) as ws:
        await _rpc(ws, 'session.resume', session_id=admitted['session_id'])
        receipt = (await _rpc(ws, 'prompt.receipt', session_id=admitted['session_id'],
                              admission_id=admitted['admission_id'])).get('result') or {}
        stopped = await _rpc(ws, 'session.interrupt', session_id=admitted['session_id'],
                             execution_generation=receipt.get('execution_generation'))
        assert 'result' in stopped, stopped

    peer.release.set()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        log = log_path.read_text(errors='replace') + '\n'.join(_gateway_logs(home))
        if 'Turn ended: reason=interrupted' in log:
            break
        await asyncio.sleep(.2)
    log = log_path.read_text(errors='replace') + '\n'.join(_gateway_logs(home))
    assert 'Turn ended: reason=interrupted' in log, log[-4000:]
    assert peer.final_text not in log, log[-2000:]
    client.kill()
    client.wait(timeout=10)
    print('P1_INTERRUPT_STILL_STOPS=' + json.dumps(
        [line for line in log.splitlines() if 'Turn ended: reason=' in line]))
