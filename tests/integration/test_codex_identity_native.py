"""Opt-in native hook contract test. All model traffic goes to a local stub.

CSM_TEST_CODEX_IDENTITY_NATIVE=1 python -m pytest tests/integration/test_codex_identity_native.py
No production CODEX_HOME, credentials, backend, or user config is used.
"""
import json
import os
import queue
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from csm.backends.codex.identity import identity_args, read_identity


@pytest.mark.skipif(os.environ.get('CSM_TEST_CODEX_IDENTITY_NATIVE') != '1' or not shutil.which('codex'),
                    reason='opt-in local Codex binary contract test')
def test_native_scoped_trust_new_thread_and_resume(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get('Content-Length', 0)))
            item = {'id': 'm1', 'type': 'message', 'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': 'OK', 'annotations': []}]}
            events = [
                ('response.created', {'response': {'id': 'r1', 'status': 'in_progress', 'output': []}}),
                ('response.output_item.added', {'output_index': 0, 'item': item}),
                ('response.output_item.done', {'output_index': 0, 'item': item}),
                ('response.completed', {'response': {'id': 'r1', 'status': 'completed', 'output': [item],
                  'usage': {'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2}}}),
            ]
            data = ''.join('event: ' + name + '\ndata: ' + json.dumps({'type': name, **body}) + '\n\n'
                           for name, body in events).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    receipts = tmp_path / 'receipts'
    args = ['codex', *identity_args(receipts), '-c', 'model_provider="csm_mock"', '-c', 'model="mock"',
            '-c', f'model_providers.csm_mock={{name="csm mock",base_url="http://127.0.0.1:{server.server_port}/v1",wire_api="responses"}}',
            'app-server']
    process = subprocess.Popen(args, env={**os.environ, 'CODEX_HOME': str(tmp_path)},
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    messages = queue.Queue()

    def reader():
        for line in process.stdout:
            messages.put(json.loads(line))

    threading.Thread(target=reader, daemon=True).start()

    def call(number, method, params):
        process.stdin.write(json.dumps({'id': number, 'method': method, 'params': params}) + '\n')
        process.stdin.flush()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            response = messages.get(timeout=max(0.1, deadline - time.monotonic()))
            if response.get('id') == number:
                assert 'error' not in response, response
                return response['result']
        pytest.fail(f'{method} timed out')

    try:
        call(1, 'initialize', {'clientInfo': {'name': 'csm-test', 'version': '1'},
                               'capabilities': {'experimentalApi': True}})
        hooks = call(2, 'hooks/list', {'cwds': [str(tmp_path)]})['data'][0]['hooks']
        assert len(hooks) == 2
        assert all(hook['trustStatus'] == 'trusted' for hook in hooks)
        threads = []
        for index in range(3):
            params = {'cwd': str(tmp_path), 'model': 'mock', 'modelProvider': 'csm_mock',
                      'approvalPolicy': 'never', 'sandbox': 'danger-full-access', 'persistExtendedHistory': True}
            if index == 2:
                params['threadId'] = threads[0]
            result = call(10 + index * 2, 'thread/resume' if index == 2 else 'thread/start', params)
            native = result['thread']['id']
            threads.append(native)
            call(11 + index * 2, 'turn/start', {'threadId': native, 'input': [{'type': 'text', 'text': 'say OK'}]})
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                receipt = read_identity(receipts, process.pid)
                if receipt and receipt['thread_id'] == native:
                    break
                time.sleep(0.05)
            assert receipt and receipt['thread_id'] == native
            # Finish the mocked turn before resuming it later.
            while time.monotonic() < deadline:
                notification = messages.get(timeout=max(0.1, deadline - time.monotonic()))
                if notification.get('method') == 'turn/completed':
                    break
            else:
                pytest.fail('mock turn did not complete')
        assert threads[0] != threads[1] and threads[2] == threads[0]
        assert not (tmp_path / 'config.toml').exists()
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        server.shutdown()
        server.server_close()
