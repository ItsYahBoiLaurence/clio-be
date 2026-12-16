import io
import json
import os
import uuid
import unittest
from unittest.mock import Mock, patch
from fastapi.testclient import TestClient
from sqlalchemy import select, update, create_engine, insert
from app import uploads, processing, integration_transcripts as integration
from app.auth import require_auth, AuthenticatedUser
import test_webhooks as fixtures


class IntegrationTests(unittest.TestCase):
    setUp = fixtures.WebhookTests.setUp
    tearDown = fixtures.WebhookTests.tearDown
    idle = fixtures.WebhookTests.idle
    register = fixtures.WebhookTests.register
    ready = fixtures.WebhookTests.ready

    def issue(self, client, sid):
        result = client.post(f"/webhooks/subscriptions/{sid}/transcript-key")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.headers["cache-control"], "no-store")
        return result.json()["api_key"]

    def test_scoped_json_and_signed_downloads(self):
        with TestClient(self.app) as client:
            sub = self.register(client)
            run = self.ready()
            token = self.issue(client, sub["id"])
            late = self.register(client, "late")
            other = self.issue(client, late["id"])
            document = {"run_id": run["id"], "segments": [], "speaker_scope": "chunk"}
            storage = Mock()
            storage.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(json.dumps(document).encode())}
            storage.generate_presigned_url.return_value = "https://storage.example/signed"
            headers = {"Authorization": "Bearer " + token}
            path = f"/integrations/transcripts/{run['id']}"
            with patch("app.uploads.storage", return_value=storage):
                self.assertEqual(client.get(path).status_code, 401)
                self.assertEqual(client.get(path, headers={"Authorization": "Bearer whsec_wrong"}).status_code, 401)
                self.assertEqual(client.get(path, headers={"Authorization": "Bearer " + other}).status_code, 404)
                response = client.get(path, headers=headers)
                self.assertEqual(response.json(), document)
                self.assertEqual(response.headers["cache-control"], "no-store")
                for format in ("json", "txt"):
                    result = client.get(path + "/access", params={"format": format}, headers=headers)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json()["format"], format)
                    self.assertIn("expires_at", result.json())
                    self.assertEqual(result.headers["cache-control"], "no-store")
                    self.assertEqual(storage.generate_presigned_url.call_args.kwargs["ExpiresIn"], 300)
                    self.assertEqual(storage.generate_presigned_url.call_args.kwargs["Params"]["Key"], "final." + format)
                self.assertEqual(client.get(path + "/access?format=original", headers=headers).status_code, 422)
                self.assertEqual(client.get(f"/integrations/transcripts/{uuid.uuid4()}", headers=headers).status_code, 404)
                self.settings.webhooks_enabled = False
                self.assertEqual(client.get(path, headers=headers).status_code, 200)
                with self.db.begin() as conn:
                    conn.execute(update(processing.runs).values(status="Processing"))
                self.assertEqual(client.get(path, headers=headers).status_code, 409)

    def test_rotation_revocation_ownership_and_no_privilege_escalation(self):
        with TestClient(self.app) as client:
            sub = self.register(client)
            run = self.ready()
            route = f"/webhooks/subscriptions/{sub['id']}/transcript-key"
            path = f"/integrations/transcripts/{run['id']}"
            first = self.issue(client, sub["id"])
            listing = client.get("/webhooks/subscriptions").json()
            self.assertNotIn(first, json.dumps(listing))
            self.assertNotIn("digest", json.dumps(listing))
            second = self.issue(client, sub["id"])
            self.assertEqual(client.get(path, headers={"Authorization": "Bearer " + first}).status_code, 401)
            self.app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("other", "s")
            self.assertEqual(client.post(route).status_code, 404)
            self.assertEqual(client.delete(route).status_code, 404)
            self.app.dependency_overrides.clear()
            self.assertEqual(client.get("/webhooks/subscriptions", headers={"Authorization": "Bearer " + second}).status_code, 401)
            self.assertEqual(client.post(route, headers={"Authorization": "Bearer " + second}).status_code, 401)
            self.app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("owner", "session")
            self.assertEqual(client.delete(route).status_code, 204)
            self.assertEqual(client.get(path, headers={"Authorization": "Bearer " + second}).status_code, 401)
            third = self.issue(client, sub["id"])
            self.assertEqual(client.delete(f"/webhooks/subscriptions/{sub['id']}").status_code, 204)
            self.assertEqual(client.get(path, headers={"Authorization": "Bearer " + third}).status_code, 401)
            self.assertEqual(client.post(route).status_code, 409)
            self.register(client)
            self.assertEqual(client.get(path, headers={"Authorization": "Bearer " + third}).status_code, 401)
            with self.db.connect() as conn:
                self.assertIsNotNone(conn.execute(select(integration.keys.c.revoked_at)).scalar_one())

    def test_invalid_artifact_is_unavailable(self):
        with TestClient(self.app) as client:
            sub = self.register(client)
            run = self.ready()
            token = self.issue(client, sub["id"])
            with patch("app.uploads.storage") as storage:
                for data in (b"invalid JSON", b'{"run_id":"wrong"}'):
                    storage.return_value.get_object.return_value = {"Body": io.BytesIO(data)}
                    self.assertEqual(client.get(f"/integrations/transcripts/{run['id']}", headers={"Authorization": "Bearer " + token}).status_code, 503)


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "Use compose.test.yaml")
class PostgreSQLIntegrationTests(IntegrationTests):
    def setUp(self):
        from sqlalchemy.engine import make_url
        super().setUp()
        url = make_url(os.environ["TEST_DATABASE_URL"])
        if url.host != "pg-test" or url.database != "clio_test":
            raise RuntimeError("Disposable pg-test required")
        self.db.dispose()
        self.db = create_engine(url)
        uploads.metadata.drop_all(self.db)
        uploads.metadata.create_all(self.db)
        uploads.engine.return_value = self.db
        with self.db.begin() as conn:
            conn.execute(insert(uploads.submissions).values(**self.row))
            processing.enqueue(conn, self.row)

    def tearDown(self):
        uploads.metadata.drop_all(self.db)
        super().tearDown()
