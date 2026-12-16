import io
import json
import unittest
import wave
import shutil
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert, select, update
from sqlalchemy.pool import StaticPool
from app import uploads, processing
from app.auth import AuthenticatedUser, require_auth
from app.config import Settings
from app.main import create_app
from app.worker import execute, normalize


class ProcessingTests(unittest.TestCase):
    def test_outbox_recovers_missing_messages_and_publication_failures(self):
        from app.dispatch import dispatch_once
        from sqlalchemy import delete
        with self.db.begin() as conn:
            processing.enqueue(conn, self.row)
        published = []
        dispatch_once(published.append)
        self.assertEqual(len(published), 1)
        dispatch_once(published.append)
        self.assertEqual(len(published), 1)
        with self.db.begin() as conn:
            conn.execute(delete(processing.outbox))
        dispatch_once(published.append)
        self.assertEqual(len(published), 2)
        run = processing.claim(published[0])
        self.assertIsNone(processing.claim(published[0]))
        with self.db.begin() as conn:
            conn.execute(update(processing.runs).values(lease_until=uploads.now() - timedelta(seconds=1)))
        dispatch_once(published.append)
        self.assertEqual(len(published), 3)
        recovered = processing.claim(published[0])
        self.assertNotEqual(run['token'], recovered['token'])
        with self.db.begin() as conn:
            conn.execute(update(processing.runs).values(status='Queued', available_at=uploads.now()))
        dispatch_once(Mock(side_effect=ConnectionError('broker offline')))
        with self.db.connect() as conn:
            self.assertEqual(conn.execute(select(processing.runs.c.status)).scalar_one(), 'Queued')
            self.assertEqual(len(conn.execute(select(processing.outbox)).all()), 1)

    def test_saved_dummy_confirmation_does_not_enqueue(self):
        with patch('app.uploads.storage'), TestClient(self.app) as client:
            self.assertEqual(client.post('/submissions/submission/files/video/complete').status_code, 200)
        with self.db.connect() as conn:
            self.assertEqual(len(conn.execute(select(processing.runs)).all()), 0)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg/ffprobe required")
    def test_real_media_extraction_across_chunks(self):
        self.settings.transcription_chunk_seconds = 30
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "fixture.mp4"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=size=32x32:rate=1", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000", "-t", "31", "-c:v", "libx264", "-c:a", "aac", str(video)], check=True, capture_output=True, timeout=30)
            stored = {"original": video.read_bytes()}
        with self.db.begin() as conn:
            processing.enqueue(conn, self.row)
        s3 = Mock()
        s3.head_object.return_value = {"ETag": "etag"}
        s3.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(stored[kw["Key"]])}
        s3.put_object.side_effect = lambda **kw: stored.update({kw["Key"]: kw["Body"]})
        adapter = SimpleNamespace(name="test", model="test", transcribe=lambda path: {"segments": [{"start": 0, "end": 0.5, "speaker": 0, "text": "test"}], "words": [{"start": 0, "end": 0.5, "speaker": 0, "word": "test"}]})
        with patch("app.uploads.storage", return_value=s3):
            execute(processing.claim(), adapter)
        with self.db.connect() as conn:
            run = conn.execute(select(processing.runs)).mappings().one()
            self.assertEqual(run["status"], "Ready")
            result = json.loads(stored[run["payload"]["artifacts"]["json"]])
        self.assertEqual(len(result["segments"]), 2)
        self.assertGreaterEqual(result["words"][1]["start"], 30)
        self.assertEqual(result["words"][1]["speaker"], "chunk-2:speaker-0")

    def setUp(self):
        self.db = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        uploads.metadata.create_all(self.db)
        self.settings = Settings(_env_file=None, clerk_secret_key="test", clerk_issuer_url="https://clerk.example", clerk_authorized_parties=["http://localhost:5173"], b2_bucket="test", transcription_enabled=True)
        at = uploads.now()
        self.row = dict(id="submission", owner="owner", request_key="key", fingerprint="f", kind="videos", status="Saved", created_at=at, activity_at=at, payload={"title": "Meeting", "files": [{"id": "video", "key": "original", "version_id": "v1", "etag": "etag", "stored": True, "filename": "meeting.mp4", "size_bytes": 1}]})
        with self.db.begin() as conn:
            conn.execute(insert(uploads.submissions).values(**self.row))
        self.patches = [patch("app.uploads.engine", return_value=self.db), patch("app.uploads.get_settings", return_value=self.settings), patch("app.main.get_settings", return_value=self.settings), patch("app.cors.get_settings", return_value=self.settings), patch("app.main.cleanup_expired")]
        for p in self.patches:
            p.start()
        self.app = create_app()
        self.app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("owner", "session")

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.db.dispose()

    def test_enqueue_is_idempotent_and_snapshots_source(self):
        with self.db.begin() as conn:
            processing.enqueue(conn, self.row)
            processing.enqueue(conn, self.row)
            rows = conn.execute(select(processing.runs)).mappings().all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"]["version_id"], "v1")

    def test_access_and_retry_idempotency_and_disabled_gate(self):
        with TestClient(self.app) as client:
            self.assertEqual(client.get("/submissions/submission/processing").json()["files"][0]["status"], "NotStarted")
            url = "/submissions/submission/files/video/transcription"
            self.assertEqual(client.post(url, headers={"Idempotency-Key": "first"}).status_code, 202)
            self.app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("reader", "session")
            self.assertEqual(client.get("/submissions/submission/processing").status_code, 200)
            self.assertEqual(client.post(url, headers={"Idempotency-Key": "other"}).status_code, 403)
            self.assertEqual(client.get("/submissions/submission/files/video/transcript").status_code, 409)
            self.app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("owner", "session")
            with self.db.begin() as conn:
                conn.execute(update(processing.runs).values(status="Failed"))
            self.assertEqual(client.post(url, headers={"Idempotency-Key": "first"}).json()["status"], "Failed")
            self.assertEqual(client.post(url, headers={"Idempotency-Key": "retry"}).json()["status"], "Queued")
            self.settings.transcription_enabled = False
            self.assertEqual(client.post(url, headers={"Idempotency-Key": "new"}).status_code, 503)

    def test_abandoned_lease_recovery_and_stale_writer(self):
        with self.db.begin() as conn:
            processing.enqueue(conn, self.row)
        first = processing.claim()
        self.assertIsNone(processing.claim())
        with self.db.begin() as conn:
            conn.execute(update(processing.runs).values(lease_until=uploads.now() - timedelta(seconds=1)))
        second = processing.claim()
        self.assertNotEqual(first["token"], second["token"])
        with self.assertRaises(RuntimeError):
            processing.checkpoint(first, stage="stale")
        processing.checkpoint(second, stage="current")

    def test_chunk_offsets_and_speaker_scope(self):
        result = {"segments": [{"start": 1, "end": 2, "text": "Hello", "speaker": 1}]}
        segment = normalize(result, 600, 10, 1)[0]
        self.assertEqual(segment["start"], 601)
        self.assertEqual(segment["speaker"], "chunk-2:speaker-1")
        with self.assertRaises(ValueError):
            normalize({"segments": [{"start": float("nan"), "end": 2, "text": "bad"}]}, 0, 10, 0)

    def test_saved_confirmation_atomically_enqueues_all_videos_once(self):
        second = {**self.row["payload"]["files"][0], "id": "second", "key": "second"}
        self.row["payload"]["files"].append(second)
        with self.db.begin() as conn:
            conn.execute(update(uploads.submissions).values(payload=self.row["payload"], status="Uploading"))
        with patch("app.uploads.storage"), TestClient(self.app) as client:
            for _ in range(2):
                response = client.post("/submissions/submission/files/video/complete")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], "Saved")
        with self.db.connect() as conn:
            self.assertEqual(len(conn.execute(select(processing.runs)).all()), 2)

    def test_no_audio_is_terminal_and_keeps_upload_saved(self):
        with self.db.begin() as conn:
            processing.enqueue(conn, self.row)
        s3 = Mock()
        s3.head_object.return_value = {"ETag": "etag"}
        s3.get_object.return_value = {"Body": io.BytesIO(b"original")}
        with patch("app.uploads.storage", return_value=s3), patch("app.worker.subprocess.run", return_value=SimpleNamespace(stdout=b'{"streams":[]}')):
            execute(processing.claim(), SimpleNamespace(name="test", model="test"))
        with self.db.connect() as conn:
            self.assertEqual(conn.execute(select(processing.runs.c.status)).scalar_one(), "Failed")
            self.assertEqual(conn.execute(select(uploads.submissions.c.status)).scalar_one(), "Saved")

    def test_worker_persists_ready_and_reuses_chunk_checkpoint(self):
        with self.db.begin() as conn:
            processing.enqueue(conn, self.row)
        stored = {}
        s3 = Mock()
        s3.head_object.return_value = {"ETag": "etag"}
        s3.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(stored.get(kw["Key"], b"original"))}
        s3.put_object.side_effect = lambda **kw: stored.update({kw["Key"]: kw["Body"]})
        adapter = SimpleNamespace(name="test", model="test", transcribe=Mock(return_value={"segments": [{"start": 0, "end": 1, "speaker": 1, "text": "Hello"}]}))

        def media_command(args, **kwargs):
            if args[0] == "ffprobe":
                return SimpleNamespace(stdout=json.dumps({"streams": [{"codec_type": "audio", "index": 0}]}).encode())
            filename = Path(args[-1].replace("%06d", "000000"))
            with wave.open(str(filename), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16000)
                audio.writeframes(b"\0\0" * 16000)

        with patch("app.uploads.storage", return_value=s3), patch("app.worker.subprocess.run", side_effect=media_command):
            execute(processing.claim(), adapter)
            with self.db.begin() as conn:
                run = conn.execute(select(processing.runs)).mappings().one()
                self.assertEqual(run["status"], "Ready")
                artifact = json.loads(stored[run["payload"]["artifacts"]["json"]])
                self.assertEqual(artifact["segments"][0]["text"], "Hello")
                conn.execute(update(processing.runs).values(status="Queued", available_at=uploads.now()))
            execute(processing.claim(), adapter)
            self.assertEqual(adapter.transcribe.call_count, 1)
