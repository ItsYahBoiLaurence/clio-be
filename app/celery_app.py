"""Messages contain only run IDs; all execution state lives in PostgreSQL."""
import importlib
from celery import Celery
from app.config import get_settings

settings = get_settings()
celery_app = Celery("clio", broker=settings.redis_url.get_secret_value())
celery_app.conf.update(
    task_serializer="json", accept_content=["json"], task_ignore_result=True,
    task_acks_late=True, task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1, broker_connection_retry_on_startup=True,
    broker_connection_timeout=5, task_publish_retry=False,
    broker_transport_options={"visibility_timeout": 3600, "socket_connect_timeout": 5, "socket_timeout": 5},
)


@celery_app.task(name="clio.transcribe")
def transcribe(run_id):
    from app.processing import claim
    from app.worker import execute
    settings = get_settings()
    if not settings.transcription_enabled:
        return
    adapter = importlib.import_module(settings.transcription_adapter).create_adapter()
    adapter.validate_configuration()
    run = claim(run_id)
    if run:
        execute(run, adapter)
