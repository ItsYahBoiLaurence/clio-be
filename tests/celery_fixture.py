"""Synthetic checkpoint task used only by the isolated container tests."""
import os
import time
from celery import Celery
from sqlalchemy import create_engine
from app import uploads
from app.processing import claim, checkpoint

if not os.environ['TEST_DATABASE_URL'].startswith('postgresql+psycopg://clio:test-only@pg-test:5432/clio_test'):
    raise RuntimeError('Test database required')
broker = os.environ['TEST_REDIS_URL']
if not broker.startswith('redis://redis-test:6379/'):
    raise RuntimeError('Test Redis required')
fixture = Celery('checkpoint-fixture', broker=broker)
fixture.conf.update(task_acks_late=True, task_reject_on_worker_lost=True, task_ignore_result=True, worker_prefetch_multiplier=1)


@fixture.task(name='fixture.resume')
def resume(run_id):
    uploads.engine = lambda: create_engine(os.environ['TEST_DATABASE_URL'])
    run = claim(run_id)
    if not run:
        return
    payload = dict(run['payload'])
    if not payload['chunks']:
        payload['chunks'] = [{'index': 0, 'key': 'synthetic-checkpoint'}]
        checkpoint(run, payload=payload)
        time.sleep(60)  # Parent test kills this worker after observing the checkpoint.
    checkpoint(run, status='Ready', payload=payload, lease_until=None)
