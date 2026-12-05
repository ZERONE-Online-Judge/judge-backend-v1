"""Real local HTTP and POSIX ownership proof, with a modeled remote service.

The HTTP server below is deliberately NOT Core Judge. Its tombstone behavior
models the already-tested Core contract; these tests establish wrapper ordering
and restart persistence, not a new actual Core scheduler/race proof.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import SecretStr

from app.services import package_operation_cleanup as cleanup
from app.settings import settings


CHILD = r'''
import os
from app.settings import settings
from pydantic import SecretStr
settings.core_judge_api_url=os.environ['SYNTHETIC_CORE_URL']
settings.core_judge_token=SecretStr('synthetic-contest-service-token-123456')
settings.core_judge_worker_secret=SecretStr('synthetic-contest-relay-secret-123456')
settings.package_operation_root=os.environ['SYNTHETIC_SHARED_ROOT']
from app.services.package_execution import execute
execute({'command':['./program'],'cpu_ms':1000,'memory_mb':128,'output_bytes':4096,
         'wall_seconds':3,'output_file':'stdout','compile_language':None,'export_files':[]},
        {'.input':(b'',False)})
'''


class Model:
    def __init__(self, delay_create=False):
        self.delay_create = delay_create
        self.post_seen = threading.Event()
        self.release_create = threading.Event()
        self.created = threading.Event()
        self.operation = None
        self.cancelled = set()
        self.jobs = {}
        self.block_delete = False
        self.lock = threading.Lock()


@pytest.fixture
def modeled_http():
    running = []
    def start(delay=False):
        model = Model(delay)
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def reply(self, value, status=200):
                content = json.dumps({'data': value}).encode()
                try:
                    self.send_response(status);self.send_header('Content-Length', str(len(content)))
                    self.end_headers();self.wfile.write(content)
                except OSError:
                    pass  # The API was intentionally SIGKILLed mid-request.
            def do_PUT(self):
                size = int(self.headers.get('Content-Length', '0'))
                assert size < 65536
                self.rfile.read(size)
                self.reply({})
            def do_POST(self):
                value = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                model.operation = value['id'];model.post_seen.set()
                if model.delay_create:
                    assert model.release_create.wait(5)
                with model.lock:
                    status = 'cancelled' if model.operation in model.cancelled else 'waiting'
                    model.jobs[model.operation] = status
                model.created.set()
                self.reply({'id': model.operation, 'service': 'contest', 'status': status})
            def do_GET(self):
                operation = self.path.rsplit('/', 1)[-1]
                self.reply({'id': operation, 'service': 'contest', 'status': model.jobs.get(operation, 'waiting')})
            def do_DELETE(self):
                operation = self.path.rsplit('/', 1)[-1]
                if model.block_delete:
                    self.reply(None, status=404);return
                with model.lock:
                    model.cancelled.add(operation);model.jobs[operation] = 'cancelled'
                self.reply({'id': operation, 'service': 'contest', 'status': 'cancelled'})
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
        running.append((server, thread, model))
        return model, f'http://127.0.0.1:{server.server_port}/api'
    yield start
    for server, thread, model in running:
        model.release_create.set()
        server.shutdown();server.server_close();thread.join(3)


@pytest.mark.parametrize('delay_create', [False, True])
def test_actual_api_process_sigkill_and_shared_root_recovery_with_modeled_http(monkeypatch, tmp_path, modeled_http, delay_create):
    model, origin = modeled_http(delay_create)
    root = tmp_path / 'persistent-api-blue-green-volume'
    monkeypatch.setattr(settings, 'core_judge_api_url', origin)
    monkeypatch.setattr(settings, 'core_judge_token', SecretStr('synthetic-contest-service-token-123456'))
    monkeypatch.setattr(settings, 'core_judge_worker_secret', SecretStr('synthetic-contest-relay-secret-123456'))
    child = subprocess.Popen([sys.executable, '-c', CHILD],
        env={**os.environ, 'SYNTHETIC_CORE_URL': origin, 'SYNTHETIC_SHARED_ROOT': str(root)},
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        assert model.post_seen.wait(5), (child.poll(), child.stderr.read(1000) if child.poll() is not None else '')
        operation = model.operation
        intent = root / ('package-' + operation) / 'intent.json'
        assert intent.exists() and json.loads(intent.read_text())['operation_id'] == operation
        assert cleanup.recover(root)['active'] == 1
        os.kill(child.pid, signal.SIGKILL);child.wait(timeout=5)
        assert child.returncode == -signal.SIGKILL and intent.exists()
        model.block_delete = True
        result = cleanup.recover(Path(str(root)))
        assert result['failed'] == 1 and intent.exists()  # Older/uncertain404 stays recoverable.
        model.block_delete = False
        result = cleanup.recover(Path(str(root)))
        assert result['removed'] == 1 and not intent.parent.exists()
        assert operation in model.cancelled
        model.release_create.set()
        assert model.created.wait(3)
        assert model.jobs[operation] == 'cancelled'
        assert not list((root / '.workspace-registry').glob('*.json'))
    finally:
        model.release_create.set()
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5);child.stderr.close()
