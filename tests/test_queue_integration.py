"""Opt-in isolated PostgreSQL/Redis tests, never developer infrastructure."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from sqlalchemy import create_engine, select, update
from sqlalchemy.engine import make_url
from app import uploads, processing
from app.dispatch import dispatch_once
from test_processing import ProcessingTests as BaseTests


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'Use compose.test.yaml')
class PostgreSQLQueueTests(BaseTests):
    def test_actual_worker_death_and_checkpoint_resume(self):
        import signal
        import subprocess
        import sys
        import time
        from celery_fixture import fixture
        with self.db.begin() as conn:
            processing.enqueue(conn, self.row)
            run_id = conn.execute(select(processing.runs.c.id)).scalar_one()
        environment = {**os.environ, 'PYTHONPATH': '/app/tests:/app'}
        processes = []

        def worker():
            process = subprocess.Popen([sys.executable, '-m', 'celery', '-A', 'celery_fixture:fixture', 'worker', '--concurrency=1', '--loglevel=WARNING', '-Q', 'checkpoint-test'], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            processes.append(process)
            return process

        def wait_for(predicate):
            for _ in range(60):
                with self.db.connect() as conn:
                    row = conn.execute(select(processing.runs).where(processing.runs.c.id == run_id)).mappings().one()
                if predicate(row):
                    return row
                time.sleep(0.25)
            self.fail('Synthetic Celery worker did not reach expected checkpoint')

        try:
            first = worker()
            dispatch_once(lambda sid: fixture.send_task('fixture.resume', args=[sid], queue='checkpoint-test'))
            wait_for(lambda row: len(row['payload']['chunks']) == 1)
            os.killpg(first.pid, signal.SIGKILL)
            first.wait(timeout=5)
            with self.db.begin() as conn:
                conn.execute(update(processing.runs).where(processing.runs.c.id == run_id).values(lease_until=uploads.now() - timedelta(seconds=1)))
            worker()
            dispatch_once(lambda sid: fixture.send_task('fixture.resume', args=[sid], queue='checkpoint-test'))
            result = wait_for(lambda row: row['status'] == 'Ready')
            self.assertEqual(len(result['payload']['chunks']), 1)
            self.assertEqual(result['attempts'], 2)
        finally:
            for process in processes:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)

    def setUp(self):
        url = make_url(os.environ['TEST_DATABASE_URL'])
        if url.host != 'pg-test' or url.database != 'clio_test':
            raise RuntimeError('Integration tests require the disposable pg-test database')
        super().setUp()
        self.db.dispose()
        self.db = create_engine(url)
        uploads.metadata.drop_all(self.db)
        uploads.metadata.create_all(self.db)
        uploads.engine.return_value = self.db
        from sqlalchemy import insert
        with self.db.begin() as conn:
            conn.execute(insert(uploads.submissions).values(**self.row))

    def tearDown(self):
        uploads.metadata.drop_all(self.db)
        super().tearDown()

    def test_concurrent_claim_and_redis_message_loss(self):
        import redis
        redis_url = os.environ['TEST_REDIS_URL']
        if not redis_url.startswith('redis://redis-test:6379/'):
            raise RuntimeError('Dedicated test Redis required')
        broker = redis.Redis.from_url(redis_url)
        broker.flushdb()
        with self.db.begin() as conn:
            processing.enqueue(conn, self.row)
            run_id = conn.execute(select(processing.runs.c.id)).scalar_one()
        dispatch_once(lambda sid: broker.lpush('clio-test', sid))
        self.assertEqual(broker.llen('clio-test'), 1)
        broker.flushdb()
        with self.db.begin() as conn:
            conn.execute(update(processing.outbox).values(publish_after=uploads.now() - timedelta(seconds=1)))
        dispatch_once(lambda sid: broker.lpush('clio-test', sid))
        self.assertEqual(broker.llen('clio-test'), 1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(processing.claim, [run_id, run_id]))
        self.assertEqual(sum(r is not None for r in results), 1)
