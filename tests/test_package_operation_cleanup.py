"""Package API ownership is durable before remote work, including hard kills."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.services import package_builder as builder, package_execution as execution
from app.settings import settings


def configure(monkeypatch, root):
    monkeypatch.setattr(settings, "core_judge_api_url", "http://core.test/api")
    monkeypatch.setattr(settings, "core_judge_token", SecretStr("synthetic-service-token"))
    monkeypatch.setattr(settings, "core_judge_worker_secret", SecretStr("synthetic-relay-secret"))
    monkeypatch.setattr(execution, "settings", SimpleNamespace(
        core_judge_enabled=True, package_operation_root=str(root)))


def test_operation_intent_is_durable_before_any_remote_post(monkeypatch, tmp_path):
    root = tmp_path / "shared-operations"
    configure(monkeypatch, root)
    from app.workers.core_judge import JudgeClient
    seen = {}
    def request(self, method, path, payload=None, **kwargs):
        if method == "PUT":
            return {}
        if method == "POST":
            operation = payload["id"]
            intent = root / ("package-" + operation) / "intent.json"
            assert intent.is_file(), "Remote POST has no durable API operation intent"
            value = json.loads(intent.read_text())
            assert value["operation_id"] == operation and value["service"] == "contest"
            assert intent.stat().st_mode & 0o777 == 0o600
            seen["intent"] = intent
            return {"status": "completed", "result": {"status": "ok", "exit_code": 0,
                    "output_base64": "", "stderr": "", "artifacts": {}}}
        if method == "DELETE":
            return {"id": path.rsplit("/", 1)[-1], "service": "contest", "status": "cancelled"}
        raise AssertionError("Unexpected request")
    monkeypatch.setattr(JudgeClient, "request", request)
    execution.execute(builder._configuration("cpp17", ["./program"]), {".input": (b"", False)})
    assert not seen["intent"].parent.exists()
    assert not list((root / ".workspace-registry").glob("*.json"))


def test_shared_registry_mirror_is_byte_identical():
    import hashlib
    from app.services import workspace_registry
    path = Path(workspace_registry.__file__)
    proof = json.loads(path.with_suffix('.provenance.json').read_text())
    assert proof['transformation'] == 'None; byte-identical'
    assert hashlib.sha256(path.read_bytes()).hexdigest() == proof['source_sha256'] == proof['mirror_sha256']


def test_fsync_precedes_remote_post(monkeypatch, tmp_path):
    import os
    from app.services import package_operation_cleanup as cleanup
    configure(monkeypatch, tmp_path / 'ops')
    original = os.fsync
    synced = []
    def fsync(fd):
        synced.append(os.readlink(f'/proc/self/fd/{fd}'))
        return original(fd)
    monkeypatch.setattr(cleanup.os, 'fsync', fsync)
    from app.workers.core_judge import JudgeClient
    def request(self, method, path, payload=None, **kwargs):
        if method == 'PUT':
            return {}
        assert method == 'POST'
        root = tmp_path / 'ops' / ('package-' + payload['id'])
        assert str(root / 'intent.json') in synced
        assert str(root) in synced and str(root.parent / '.workspace-registry') in synced
        return {'status': 'completed', 'result': {'status': 'ok', 'exit_code': 0, 'output_base64': '', 'stderr': '', 'artifacts': {}}}
    monkeypatch.setattr(JudgeClient, 'request', request)
    execution.execute(builder._configuration('cpp17', ['./program']), {'.input': (b'', False)})


@pytest.mark.parametrize('receipt', [None, {}, {'id': 'bad', 'service': 'contest', 'status': 'cancelled'},
    {'id': 'replace', 'service': 'editor', 'status': 'cancelled'},
    {'id': 'replace', 'service': 'contest', 'status': 'waiting'}])
def test_uncertain_cancellation_keeps_intent_until_matching_ack(monkeypatch, tmp_path, receipt):
    from app.services import package_operation_cleanup as cleanup
    root = tmp_path / 'ops'
    configure(monkeypatch, root)
    from app.workers.core_judge import JudgeClient
    seen = {}
    def request(self, method, path, payload=None, **kwargs):
        if method == 'PUT':
            return {}
        if method == 'POST':
            seen['id'] = payload['id']
            raise ValueError('Synthetic POST response lost')
        assert method == 'DELETE'
        return {**receipt, 'id': seen['id']} if receipt and receipt.get('id') == 'replace' else receipt
    monkeypatch.setattr(JudgeClient, 'request', request)
    with pytest.raises(execution.AppError) as error:
        execution.execute(builder._configuration('cpp17', ['./program']), {'.input': (b'', False)})
    assert error.value.status_code == 503
    intent = root / ('package-' + seen['id']) / 'intent.json'
    assert intent.exists()
    monkeypatch.setattr(cleanup, 'cancel', lambda operation, actor: {'id': operation, 'service': 'contest', 'status': 'cancelled'})
    assert cleanup.recover(root)['removed'] == 1
    assert not intent.parent.exists()


def test_acknowledged_cancel_removes_intent_and_preserves_error(monkeypatch, tmp_path):
    root = tmp_path / 'ops'
    configure(monkeypatch, root)
    from app.workers.core_judge import JudgeClient
    def request(self, method, path, payload=None, **kwargs):
        if method == 'PUT':
            return {}
        if method == 'POST':
            raise ValueError('Synthetic POST response lost')
        return {'id': path.rsplit('/', 1)[-1], 'service': 'contest', 'status': 'cancelled'}
    monkeypatch.setattr(JudgeClient, 'request', request)
    with pytest.raises(execution.AppError):
        execution.execute(builder._configuration('cpp17', ['./program']), {'.input': (b'', False)})
    assert not list(root.glob('package-*'))
    assert not list((root / '.workspace-registry').glob('*.json'))


def test_upload_failure_creates_no_job_and_cleans_local_intent(monkeypatch, tmp_path):
    root = tmp_path / 'ops'
    configure(monkeypatch, root)
    from app.workers.core_judge import JudgeClient
    def request(self, method, path, **kwargs):
        assert method == 'PUT'
        raise ValueError('Synthetic upload failure')
    monkeypatch.setattr(JudgeClient, 'request', request)
    with pytest.raises(execution.AppError):
        execution.execute(builder._configuration('cpp17', ['./program']), {'.input': (b'', False)})
    assert not list(root.glob('package-*'))
    assert not list((root / '.workspace-registry').glob('*.json'))


def test_failed_persistence_sends_no_remote_request_and_recovers_empty_owned_path(monkeypatch, tmp_path):
    from app.services import package_operation_cleanup as cleanup
    configure(monkeypatch, tmp_path / 'ops')
    original = cleanup.os.open
    def failed(path, *args, **kwargs):
        if Path(path).name == 'intent.json':
            raise OSError('Synthetic full metadata filesystem')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(cleanup.os, 'open', failed)
    from app.workers.core_judge import JudgeClient
    monkeypatch.setattr(JudgeClient, 'request', lambda *a, **k: pytest.fail('Dispatched before persistent ownership'))
    with pytest.raises(execution.AppError):
        execution.execute(builder._configuration('cpp17', ['./program']), {'.input': (b'', False)})
    monkeypatch.setattr(cleanup.os, 'open', original)
    monkeypatch.setattr(cleanup, 'cancel', lambda *a: pytest.fail('No intent existed, so no POST was possible'))
    assert cleanup.recover(tmp_path / 'ops')['removed'] == 1


def test_recovery_preserves_active_owner_unknown_files_and_legacy_directory(monkeypatch, tmp_path):
    from app.services import package_operation_cleanup as cleanup
    from app.services.workspace_registry import WorkspaceRegistry
    root = tmp_path / 'shared'
    calls = []
    monkeypatch.setattr(cleanup, 'cancel', lambda operation, actor: calls.append(operation) or {'id': operation, 'service': 'contest', 'status': 'cancelled'})
    unknown = root / 'user-files'
    root.mkdir();unknown.mkdir();(unknown / 'saved').write_text('preserve')
    with cleanup.owned('a' * 32, root=root) as active:
        with cleanup.owned('b' * 32, root=root) as dirty:
            (dirty.path / 'unknown').write_text('preserve')
        result = cleanup.recover(root)
        assert result['active'] == 1 and result['failed'] == 1 and calls == []
        assert (dirty.path / 'unknown').exists()
        assert (unknown / 'saved').read_text() == 'preserve'
        active.finish()
    with WorkspaceRegistry(root).lease(root / 'other-marked-kind', 'editor') as other:
        other.mkdir()
    assert cleanup.recover(root)['failed'] == 2
    assert other.exists() and dirty.path.exists()


def test_recovery_is_bounded_and_retry_preserves_completed_result(monkeypatch, tmp_path):
    from app.services import package_operation_cleanup as cleanup
    root = tmp_path / 'shared'
    for identifier in ['a' * 32, 'b' * 32, 'c' * 32]:
        with cleanup.owned(identifier, root=root):
            pass
    calls = []
    monkeypatch.setattr(cleanup, 'cancel', lambda operation, actor: calls.append(operation) or {'id': operation, 'service': 'contest', 'status': 'completed'})
    result = cleanup.recover(root, max_cancellations=1)
    assert result == {'removed': 1, 'active': 0, 'invalid': 0, 'failed': 0, 'deferred': 2}
    assert len(calls) == 1
    assert cleanup.recover(root)['removed'] == 2
    assert not list((root / '.workspace-registry').glob('*.json'))


def _live_owner(root, operation, channel):
    from app.services.package_operation_cleanup import owned
    with owned(operation, root=root) as intent:
        channel.send(True)
        if channel.poll(15):
            channel.recv()
        intent.finish()
    channel.close()


def test_actual_posix_sigkill_releases_only_dead_owner_and_shared_root_survives(monkeypatch, tmp_path):
    import multiprocessing as mp
    import os
    import signal
    from app.services import package_operation_cleanup as cleanup
    context = mp.get_context('fork')
    root = tmp_path / 'persistent-shared-volume'
    processes, channels = [], []
    try:
        for identifier in ['a' * 32, 'b' * 32]:
            parent, child = context.Pipe()
            worker = context.Process(target=_live_owner, args=(root, identifier, child))
            worker.start();child.close()
            processes.append(worker);channels.append(parent)
            assert parent.poll(5) and parent.recv()
        calls = []
        monkeypatch.setattr(cleanup, 'cancel', lambda operation, actor: calls.append(operation) or {'id': operation, 'service': 'contest', 'status': 'cancelled'})
        assert cleanup.recover(root)['active'] == 2
        os.kill(processes[0].pid, signal.SIGKILL);processes[0].join(5)
        assert processes[0].exitcode == -signal.SIGKILL
        # A new recovery owner opens the same persistent path after API death.
        result = cleanup.recover(Path(str(root)))
        assert result['removed'] == 1 and result['active'] == 1 and calls == ['a' * 32]
        assert not (root / ('package-' + 'a' * 32)).exists()
        assert (root / ('package-' + 'b' * 32) / 'intent.json').exists()
        channels[1].send(True);processes[1].join(5)
        assert processes[1].exitcode == 0
        assert not list((root / '.workspace-registry').glob('*.json'))
    finally:
        for worker, channel in zip(processes, channels):
            if worker.is_alive():
                worker.kill()
            worker.join(5);worker.close();channel.close()


def test_recovery_phase_timeout_overrides_long_normal_api_timeout(monkeypatch):
    import httpx
    from app.services import package_operation_cleanup as cleanup
    seen = {}
    def request(self, *args, **kwargs):
        seen.update(kwargs)
        return 'synthetic-response'
    monkeypatch.setattr(httpx.Client, 'request', request)
    with cleanup._RecoveryHTTP() as client:
        assert client.request('DELETE', 'http://synthetic', timeout=httpx.Timeout(120)) == 'synthetic-response'
    assert seen['timeout'].connect == 1 and seen['timeout'].read == 2


def test_recovery_time_budget_defers_without_discarding_intents(monkeypatch, tmp_path):
    from app.services import package_operation_cleanup as cleanup
    for identifier in ['a' * 32, 'b' * 32]:
        with cleanup.owned(identifier, root=tmp_path):
            pass
    monkeypatch.setattr(cleanup, 'cancel', lambda *a: pytest.fail('Expired recovery pass called Core'))
    result = cleanup.recover(tmp_path, max_seconds=0)
    assert result['removed'] == 0 and result['deferred'] == 2 and result['failed'] == 0
    assert len(list((tmp_path / '.workspace-registry').glob('*.json'))) == 2


def test_slow_recovery_runs_independently_of_notice_coroutines(monkeypatch):
    import asyncio
    import threading
    from app.workers import notice_worker
    started, finish = threading.Event(), threading.Event()
    def slow():
        started.set()
        assert finish.wait(3)
    monkeypatch.setattr(notice_worker, 'cleanup_package_operations', slow)
    async def proof():
        task = asyncio.create_task(notice_worker.run_package_cleanup())
        try:
            assert await asyncio.to_thread(started.wait, 1)
            # This coroutine stays responsive while the recovery thread waits.
            await asyncio.wait_for(asyncio.sleep(0.01), timeout=0.2)
            assert not task.done()
        finally:
            finish.set()
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(proof())
