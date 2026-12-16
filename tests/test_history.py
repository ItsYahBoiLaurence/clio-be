import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from sqlalchemy import create_engine, insert
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient
from app.config import Settings
from app.auth import require_auth, AuthenticatedUser
from app.main import create_app
from app.uploads import metadata, submissions


class HistoryTests(unittest.TestCase):
    def test_personal_history_order_pagination_and_download_availability(self):
        database = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        metadata.create_all(database)
        at = datetime(2026, 12, 15, tzinfo=timezone.utc)
        rows = []
        for i in range(28):
            rows.append(dict(id=str(i), owner="other" if i == 27 else "me", request_key=str(i), fingerprint="test", kind="documents", status="Saved" if i % 2 else "Incomplete", created_at=at + timedelta(seconds=i), activity_at=at, payload={"title": str(i), "files": [{"id": "file", "filename": "notes.txt", "size_bytes": 1, "stored": bool(i % 2), "key": "test/key"}]}))
        with database.begin() as connection:
            connection.execute(insert(submissions), rows)
        settings = Settings(_env_file=None, clerk_secret_key="sk_test_fake", clerk_issuer_url="https://clerk.example", clerk_authorized_parties=["http://localhost:5173"])
        with patch("app.main.get_settings", return_value=settings), patch("app.cors.get_settings", return_value=settings), patch("app.uploads.get_settings", return_value=settings), patch("app.uploads.engine", return_value=database), patch("app.main.cleanup_expired"), patch("app.uploads.storage") as storage:
            app = create_app()
            app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("me", "session")
            with TestClient(app) as client:
                first = client.get("/submissions?scope=mine").json()
                self.assertEqual(len(first["items"]), 25)
                self.assertTrue(first["has_more"])
                self.assertEqual([r["id"] for r in first["items"]], [str(i) for i in range(26, 1, -1)])
                self.assertTrue(all(r["uploader_id"] == "me" for r in first["items"]))
                last = client.get("/submissions?scope=mine&offset=25").json()
                self.assertEqual([r["id"] for r in last["items"]], ["1", "0"])
                self.assertFalse(last["has_more"])
                self.assertEqual(client.get("/submissions/26/files/file/access").status_code, 409)
                storage.assert_not_called()
                storage.return_value.generate_presigned_url.return_value = "https://storage.test/signed"
                self.assertEqual(client.get("/submissions/25/files/file/access?download=true").json(), {"url": "https://storage.test/signed"})
                self.assertEqual(storage.return_value.generate_presigned_url.call_args.kwargs["ExpiresIn"], 300)
        database.dispose()
