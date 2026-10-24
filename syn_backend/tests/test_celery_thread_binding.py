"""Use real Celery task proxies across threads, but intercept sends before any I/O."""
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.parametrize("create_fallback_first", [False, True])
@pytest.mark.parametrize("windows_proxy_mode", [False, True])
def test_background_import_keeps_retry_and_matrix_on_configured_broker(
    create_fallback_first, windows_proxy_mode,
):
    script = textwrap.dedent(f"""
        from concurrent.futures import ThreadPoolExecutor
        import sys
        from types import SimpleNamespace
        from celery import Celery, current_app

        if {create_fallback_first!r}:
            assert current_app.main == 'default'

        # These dependencies are irrelevant to app binding. Never execute a
        # publisher or connect its runtime state/concurrency/database services.
        sys.modules['fastapi_app.tasks.task_state_manager'] = SimpleNamespace(
            task_state_manager=SimpleNamespace())
        sys.modules['fastapi_app.tasks.concurrency_controller'] = SimpleNamespace(
            concurrency_controller=SimpleNamespace(), ConcurrencyLimitException=RuntimeError)
        sys.modules['myUtils.analytics_db'] = SimpleNamespace(
            upsert_video_analytics_by_key=lambda *a, **k: None)

        deliveries = []
        def intercept_send(app, name, args=None, kwargs=None, **options):
            # Constructing connection metadata does not open a socket.
            with app.connection_for_write() as connection:
                deliveries.append((app.main, name, connection.transport_cls,
                                   connection.hostname, connection.port))
            return SimpleNamespace(id=options['task_id'])
        Celery.send_task = intercept_send

        def initialize_and_retry():
            from fastapi_app.tasks.celery_app import celery_app
            from fastapi_app.tasks.publish_tasks import publish_single_task, publish_batch_task
            publish_single_task.apply_async(kwargs={{'task_data': {{}}}}, task_id='test-retry')
            return celery_app, publish_single_task, publish_batch_task

        # The sync FastAPI retry handler imports task modules on a pool thread.
        with ThreadPoolExecutor(max_workers=1) as retry_pool:
            app, single, batch = retry_pool.submit(initialize_and_retry).result(timeout=15)

        # The async matrix handler later uses the same proxies on the main thread.
        assert single.app is app, f'single task selected {{single.app.main}} instead of synapse'
        assert batch.app is app, f'batch task selected {{batch.app.main}} instead of synapse'
        single.apply_async(kwargs={{'task_data': {{}}}}, task_id='test-matrix')
        batch.apply_async(kwargs={{'batch_data': {{}}}}, task_id='test-batch')

        def fresh_thread_retry():
            assert single.app is app
            single.apply_async(kwargs={{'task_data': {{}}}}, task_id='test-fresh-thread')
        with ThreadPoolExecutor(max_workers=1) as another_pool:
            another_pool.submit(fresh_thread_retry).result(timeout=15)

        assert len(deliveries) == 4
        assert all(row[0] == 'synapse' for row in deliveries), deliveries
        assert all(row[2:] == ('redis', '127.0.0.1', 16379) for row in deliveries), deliveries
        assert app.conf.result_backend == 'redis://127.0.0.1:16379/14'
        print('BINDING_OK: retry, matrix, batch and fresh thread use configured Redis')
    """)
    environment = dict(os.environ)
    environment.update({
        "CELERY_BROKER_URL": "redis://127.0.0.1:16379/13",
        "CELERY_RESULT_BACKEND": "redis://127.0.0.1:16379/14",
    })
    if windows_proxy_mode:
        environment["FORKED_BY_MULTIPROCESSING"] = "1"
    else:
        environment.pop("FORKED_BY_MULTIPROCESSING", None)
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
        env=environment, capture_output=True, text=True, errors="replace", timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "BINDING_OK" in result.stdout
