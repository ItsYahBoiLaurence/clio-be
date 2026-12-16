"""Durable PostgreSQL outbox publisher; Redis never owns job progress."""
import uuid
from datetime import timedelta
from sqlalchemy import insert, select, update
from app import uploads
from app.processing import eligible, outbox, runs


def reserve():
    at = uploads.now()
    with uploads.engine().begin() as conn:
        rows = conn.execute(select(runs.c.id).outerjoin(outbox, outbox.c.run_id == runs.c.id).where(eligible(at), (outbox.c.run_id.is_(None)) | (outbox.c.publish_after <= at)).order_by(runs.c.available_at, runs.c.id).with_for_update(of=runs, skip_locked=True).limit(25)).all()
        reservations = []
        for row in rows:
            token = str(uuid.uuid4())
            values = dict(publish_after=at + timedelta(seconds=30), token=token)
            existing = conn.execute(select(outbox.c.run_id).where(outbox.c.run_id == row.id)).first()
            if existing:
                conn.execute(update(outbox).where(outbox.c.run_id == row.id).values(**values))
            else:
                conn.execute(insert(outbox).values(run_id=row.id, **values))
            reservations.append((row.id, token))
        return reservations


def dispatch_once(publish=None):
    if publish is None:
        from app.celery_app import celery_app
        publish = lambda run_id: celery_app.send_task("clio.transcribe", args=[run_id], retry=False)
    for run_id, token in reserve():
        delay = 60
        try:
            publish(run_id)
        except Exception:
            delay = 5
        with uploads.engine().begin() as conn:
            conn.execute(update(outbox).where(outbox.c.run_id == run_id, outbox.c.token == token).values(publish_after=uploads.now() + timedelta(seconds=delay)))
        if delay == 5:
            break  # Avoid multiplying broker timeouts across the reserved batch.
