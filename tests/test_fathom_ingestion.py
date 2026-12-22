"""Signed intake through the real queue/worker; isolated DB, media API and storage."""
import base64
import hashlib
import hmac
import io
import json
import os
import time
import unittest
import wave
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert, select, update
from sqlalchemy.pool import StaticPool

from app import fathom_ingestion as fathom, processing, uploads, webhooks
from app.auth import AuthenticatedUser, require_auth
from app.config import Settings
from app.dispatch import dispatch_once
from app.main import create_app
from app.transcription_errors import PermanentProviderError, RetryableProviderError
from app.worker import execute


class FathomIngestionTests(unittest.TestCase):
    key = b"local-fathom-test-key"
    meeting = {"recording_id": 123, "title": "Filipino meeting", "is_test_event": True,
               "recording_start_time": "2026-12-22T08:41:10Z", "recording_end_time": "2026-12-22T08:44:09Z",
               "transcript_language": "tl", "transcript": [{"text": "Fathom text must not be the final transcript"}],
               "recorded_by": {"email": "test@example.com"}, "share_url": "https://fathom.video/share/test"}

    def setUp(self):
        self.db = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(self.db.dispose)
        uploads.metadata.create_all(self.db)
        self.settings = Settings(_env_file=None, clerk_secret_key="test", clerk_issuer_url="https://clerk.example",
            clerk_authorized_parties=["http://localhost:5173"], b2_bucket="test", fathom_api_key="private-test-key",
            fathom_webhook_secret="whsec_" + base64.b64encode(self.key).decode(), transcription_enabled=True,
            transcription_adapter="app.providers.openrouter_mai")
        self.enterContext(patch("app.uploads.engine", return_value=self.db))
        for target in ("app.uploads.get_settings", "app.main.get_settings", "app.cors.get_settings", "app.fathom.get_settings"):
            self.enterContext(patch(target, return_value=self.settings))
        self.s3 = self.enterContext(patch("app.uploads.storage")).return_value
        self.stored = {}
        self.heads = {}

        def upload_file(filename, bucket, key, ExtraArgs):
            value = Path(filename).read_bytes()
            self.stored[key] = value
            self.heads[key] = {"ContentLength": len(value), "Metadata": ExtraArgs["Metadata"], "ETag": "etag", "VersionId": "version"}

        self.s3.upload_file.side_effect = upload_file
        self.s3.head_object.side_effect = lambda **kw: self.heads[kw["Key"]]
        self.s3.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(self.stored[kw["Key"]])}
        self.s3.put_object.side_effect = lambda **kw: self.stored.update({kw["Key"]: kw["Body"]})
        self.adapter = SimpleNamespace(name="test-mai", model="test-mai", transcribe=Mock(return_value={
            "segments": [{"start": 0, "end": 1, "speaker": 0, "text": "Kumusta mula sa MAI."}]}))
        app = create_app()
        app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("reader", "session")
        self.client = self.enterContext(TestClient(app))

    def post(self, payload=None, webhook_id="msg_one"):
        body = json.dumps(self.meeting if payload is None else payload).encode()
        stamp = str(int(time.time()))
        signature = base64.b64encode(hmac.digest(self.key, f"{webhook_id}.{stamp}.".encode() + body, hashlib.sha256)).decode()
        return self.client.post("/integrations/fathom/webhook", content=body,
            headers={"webhook-id": webhook_id, "webhook-timestamp": stamp, "webhook-signature": "v1," + signature})

    def row(self):
        with self.db.connect() as conn:
            return dict(conn.execute(select(uploads.submissions)).mappings().one())

    def current_run(self):
        with self.db.connect() as conn:
            return dict(conn.execute(select(processing.runs)).mappings().one())

    def ready_download(self, **updates):
        return {"recording_id": 123, "download_id": "dl_test", "status": "completed",
                "video": {"url": "https://media.fathom.ai/signed?secret=never-persist",
                          "content_type": "video/mp4", "file_size_bytes": 8}, **updates}

    def execute_job(self, result=None):
        with patch("app.fathom_ingestion.api_request", return_value=result or self.ready_download()), \
             patch("app.fathom_ingestion.download", side_effect=lambda url, target, size, timeout: target.write_bytes(b"original")), \
             patch("app.worker.subprocess.run", side_effect=self.media_command):
            execute(processing.claim(), self.adapter)

    @staticmethod
    def media_command(args, **kwargs):
        if args[0] == "ffprobe":
            return SimpleNamespace(stdout=b'{"streams":[{"codec_type":"audio","index":0}]}')
        filename = Path(args[-1].replace("%06d", "000000"))
        with wave.open(str(filename), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b"\0\0" * 16000)

    def make_available(self):
        with self.db.begin() as conn:
            conn.execute(update(processing.runs).values(available_at=uploads.now() - timedelta(seconds=1)))

    def test_durable_receipt_deduplicates_recording_and_preserves_payload(self):
        first = self.post()
        self.assertEqual(first.status_code, 200)
        second = self.post({**self.meeting, "title": "Changed retry"}, webhook_id="msg_two")
        self.assertEqual(first.json(), second.json())
        self.assertEqual(self.row()["payload"]["fathom"], self.meeting)
        self.assertEqual(self.row()["owner"], fathom.OWNER)
        self.assertEqual(self.row()["status"], "Importing")
        self.s3.upload_file.assert_not_called()
        with self.db.connect() as conn:
            self.assertEqual(len(conn.execute(select(processing.outbox)).all()), 1)
        self.assertEqual(self.client.get("/submissions?scope=mine").json()["items"], [])
        shared = self.client.get("/submissions?scope=all").json()["items"][0]
        self.assertEqual(shared["source"], "fathom")
        self.assertEqual(shared["source_recording_id"], 123)
        self.assertEqual(shared["files"][0]["size_bytes"], 0)
        self.assertNotIn("fathom", shared)
        sid, fid = shared["id"], shared["files"][0]["id"]
        self.assertEqual(self.client.get(f"/submissions/{sid}/files/{fid}/access").status_code, 409)
        self.assertEqual(self.client.post(f"/submissions/{sid}/activity", json={}).status_code, 403)

    def test_ingestion_requires_valid_metadata_and_configuration(self):
        for fields in ({"recording_id": True}, {"recording_id": "123"}, {"title": " "},
                       {"recording_start_time": "bad"}, {"recording_end_time": "2026-12-20T00:00:00Z"}):
            self.assertEqual(self.post({**self.meeting, **fields}).status_code, 422)
        self.settings.fathom_api_key = None
        self.assertEqual(self.post().status_code, 503)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute(select(uploads.submissions)).all(), [])

    def test_committed_duplicate_is_acknowledged_during_config_outage(self):
        first = self.post().json()
        self.settings.fathom_api_key = None
        self.settings.transcription_enabled = False
        self.assertEqual(self.post().json(), first)

    def test_original_storage_shared_mai_pipeline_and_ready_event(self):
        receipt = self.post().json()
        self.settings.webhooks_enabled = True
        self.settings.webhook_allowed_hosts = ["receiver.example"]
        from pydantic import SecretStr
        self.settings.webhook_encryption_key = SecretStr(Fernet.generate_key().decode())
        with self.db.begin() as conn:
            conn.execute(insert(webhooks.subscriptions).values(id="subscriber", owner="reader", event_type=webhooks.EVENT_TYPE,
                callback_url="https://receiver.example/ready", secret="test", active=True, created_at=uploads.now()))
        self.execute_job()
        run, row = self.current_run(), self.row()
        self.assertEqual((run["status"], row["status"]), ("Ready", "Saved"))
        self.assertEqual(run["source"]["version_id"], "version")
        self.assertEqual(self.stored[run["source"]["key"]], b"original")
        self.assertEqual(json.loads(self.stored[run["source"]["metadata_key"]]), self.meeting)
        transcript = json.loads(self.stored[run["payload"]["artifacts"]["json"]])
        self.assertEqual(transcript["segments"][0]["text"], "Kumusta mula sa MAI.")
        self.assertEqual(transcript["source"]["recording_id"], 123)
        self.assertNotIn("never-persist", json.dumps(run, default=str))
        self.assertNotIn("never-persist", json.dumps(row, default=str))
        self.adapter.transcribe.assert_called_once()
        base = f"/submissions/{receipt['submission_id']}/files/{run['file_id']}"
        self.assertEqual(self.client.get(base + "/transcript").json(), transcript)
        self.s3.generate_presigned_url.return_value = "https://bucket.test/signed"
        self.assertEqual(self.client.get(base + "/access").status_code, 200)
        self.assertEqual(self.client.get(base + "/transcript/access?format=txt").status_code, 200)
        with self.db.connect() as conn:
            self.assertEqual(len(conn.execute(select(webhooks.events)).all()), 1)
            self.assertEqual(len(conn.execute(select(webhooks.deliveries)).all()), 1)
        self.assertEqual(self.post().json(), receipt)
        self.assertIsNone(processing.claim())

    def test_pending_generation_does_not_exhaust_attempts_and_redis_loss_recovers(self):
        self.post()
        pending = {"recording_id": 123, "download_id": "dl_test", "status": "processing"}
        for _ in range(4):
            self.execute_job(pending)
            self.assertEqual(self.current_run()["attempts"], 0)
            self.assertEqual(self.current_run()["payload"]["fathom_download_id"], "dl_test")
            self.make_available()
        self.adapter.transcribe.assert_not_called()
        published = []
        dispatch_once(published.append)
        self.assertEqual(published, [self.current_run()["id"]])
        self.execute_job()
        self.assertEqual(self.current_run()["status"], "Ready")

    def test_failed_import_does_not_claim_saved_and_operator_retry_is_idempotent(self):
        self.post()
        with patch("app.fathom_ingestion.api_request", side_effect=PermanentProviderError("Fathom denied recording access.")):
            execute(processing.claim(), self.adapter)
        self.assertEqual(self.current_run()["status"], "Failed")
        self.assertEqual(self.row()["status"], "ImportFailed")
        self.assertFalse(self.row()["payload"]["files"][0]["stored"])
        self.post()  # Duplicate delivery must not reset terminal work.
        self.assertEqual(self.current_run()["status"], "Failed")
        run_id = fathom.retry(123)
        self.assertEqual(fathom.retry(123), run_id)
        self.assertEqual(self.current_run()["status"], "Queued")
        self.execute_job()
        self.assertEqual(self.current_run()["status"], "Ready")

    def test_failed_transcription_retry_reuses_original_without_fathom_calls(self):
        self.post()
        self.adapter.transcribe.side_effect = PermanentProviderError("MAI denied this request.")
        self.execute_job()
        self.assertEqual(self.row()["status"], "Saved")
        self.assertEqual(self.current_run()["status"], "Failed")
        fathom.retry(123)
        self.adapter.transcribe.side_effect = None
        with patch("app.fathom_ingestion.api_request") as api, patch("app.worker.subprocess.run", side_effect=self.media_command):
            execute(processing.claim(), self.adapter)
        api.assert_not_called()
        self.assertEqual(self.s3.upload_file.call_count, 1)
        self.assertEqual(self.current_run()["status"], "Ready")

    def test_lost_lease_cannot_publish_stored_recording(self):
        self.post()

        def expire(*args, **kwargs):
            self.stored.clear()
            # Simulate a worker pause after B2 receipt but before DB publication.
            with self.db.begin() as conn:
                conn.execute(update(processing.runs).values(lease_until=uploads.now() - timedelta(seconds=1)))

        self.s3.put_object.side_effect = expire
        self.execute_job()
        self.assertEqual(self.row()["status"], "Importing")
        self.assertNotIn("key", self.current_run()["source"])
        self.adapter.transcribe.assert_not_called()

    def test_oversized_recording_rejected_before_download(self):
        self.post()
        result = self.ready_download()
        result["video"]["file_size_bytes"] = self.settings.video_max_bytes + 1
        with patch("app.fathom_ingestion.api_request", return_value=result), patch("app.fathom_ingestion.download") as download:
            execute(processing.claim(), self.adapter)
        download.assert_not_called()
        self.assertEqual(self.row()["status"], "ImportFailed")

    def test_expired_generation_is_requested_again_and_generation_wait_is_bounded(self):
        self.post()
        self.execute_job({"recording_id": 123, "download_id": "dl_test", "status": "expired"})
        self.assertNotIn("fathom_download_id", self.current_run()["payload"])
        self.make_available()
        payload = self.current_run()["payload"]
        payload["fathom_download_started_at"] = (uploads.now() - timedelta(hours=1)).isoformat()
        with self.db.begin() as conn:
            conn.execute(update(processing.runs).values(payload=payload))
        with patch("app.fathom_ingestion.api_request") as api:
            execute(processing.claim(), self.adapter)
        api.assert_not_called()
        self.assertEqual(self.row()["status"], "ImportFailed")

    def test_storage_failure_retries_before_any_paid_transcription(self):
        self.post()
        with patch.object(self.s3, "upload_file", side_effect=OSError("storage unavailable")):
            self.execute_job()
        self.assertEqual(self.row()["status"], "Importing")
        self.assertEqual(self.current_run()["status"], "RetryScheduled")
        self.adapter.transcribe.assert_not_called()
        self.make_available()
        self.execute_job()
        self.assertEqual(self.current_run()["status"], "Ready")

    def test_audio_only_originals_are_preserved_without_claiming_video(self):
        self.post()
        result = self.ready_download()
        result["audio"] = {**result.pop("video"), "content_type": "audio/mpeg"}
        self.execute_job(result)
        self.assertEqual(self.row()["payload"]["files"][0]["filename"], "fathom-123.mp3")
        self.assertEqual(self.current_run()["status"], "Ready")

    def test_uncertain_storage_commit_does_not_downgrade_saved_original(self):
        self.post()
        self.execute_job()
        with self.db.begin() as conn:
            conn.execute(update(processing.runs).values(status="Queued", available_at=uploads.now()))
        run = processing.claim()
        # A successful storage transaction can lose its acknowledgement before
        # the caller updates its in-memory source snapshot.
        run["source"] = {"provider": "fathom", "recording_id": 123, "bucket": "test"}
        processing.checkpoint(run, status="Failed", lease_until=None)
        self.assertEqual(self.row()["status"], "Saved")
        self.assertIn("key", self.current_run()["source"])


class FathomAPIClientTests(unittest.TestCase):
    def test_authenticated_download_api_is_bounded_and_does_not_follow_redirects(self):
        settings = SimpleNamespace(fathom_api_key=SimpleNamespace(get_secret_value=lambda: "private-key"))
        original = httpx.Client

        def handler(request):
            self.assertEqual(request.headers["X-Api-Key"], "private-key")
            self.assertEqual(str(request.url), fathom.API + "/recordings/123/download")
            return httpx.Response(202, json={"status": "processing"})

        def client(**kwargs):
            self.assertFalse(kwargs["follow_redirects"])
            self.assertFalse(kwargs["trust_env"])
            return original(**kwargs, transport=httpx.MockTransport(handler))

        with patch("app.uploads.get_settings", return_value=settings), patch("app.fathom_ingestion.httpx.Client", side_effect=client):
            self.assertEqual(fathom.api_request("POST", "/recordings/123/download"), {"status": "processing"})

    def test_api_errors_never_include_body_and_honor_retry_after(self):
        settings = SimpleNamespace(fathom_api_key=SimpleNamespace(get_secret_value=lambda: "private-key"))
        original = httpx.Client
        for status in (403, 429, 500):
            with self.subTest(status=status):
                transport = httpx.MockTransport(lambda request: httpx.Response(status, text="private response", headers={"Retry-After": "123"}))
                with patch("app.uploads.get_settings", return_value=settings), patch("app.fathom_ingestion.httpx.Client", side_effect=lambda **kw: original(**kw, transport=transport)):
                    with self.assertRaises(PermanentProviderError if status == 403 else RetryableProviderError) as raised:
                        fathom.api_request("POST", "/recordings/123/download")
                    self.assertNotIn("private", str(raised.exception))
                    if status != 403:
                        self.assertEqual(raised.exception.retry_after, 123)


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "Use compose.test.yaml")
class PostgreSQLFathomConcurrencyTests(unittest.TestCase):
    def test_concurrent_deliveries_commit_one_meeting_run_and_outbox_entry(self):
        from concurrent.futures import ThreadPoolExecutor
        from sqlalchemy.engine import make_url
        url = make_url(os.environ["TEST_DATABASE_URL"])
        if url.host != "pg-test" or url.database != "clio_test":
            raise RuntimeError("Fathom concurrency tests require the disposable pg-test database")
        db = create_engine(url)
        self.addCleanup(db.dispose)
        uploads.metadata.drop_all(db)
        self.addCleanup(lambda: uploads.metadata.drop_all(db))
        uploads.metadata.create_all(db)
        settings = Settings(_env_file=None, clerk_secret_key="test", clerk_issuer_url="https://clerk.example",
            clerk_authorized_parties=["http://localhost:5173"], b2_bucket="test", fathom_api_key="test",
            transcription_enabled=True, transcription_adapter="app.providers.openrouter_mai")
        with patch("app.uploads.engine", return_value=db), patch("app.uploads.get_settings", return_value=settings), patch("app.uploads.storage"):
            with ThreadPoolExecutor(max_workers=4) as pool:
                receipts = list(pool.map(lambda index: fathom.accept(FathomIngestionTests.meeting, f"msg_{index}"), range(4)))
        self.assertTrue(all(receipt == receipts[0] for receipt in receipts))
        with db.connect() as conn:
            for table in (uploads.submissions, processing.runs, processing.outbox):
                self.assertEqual(len(conn.execute(select(table)).all()), 1)
