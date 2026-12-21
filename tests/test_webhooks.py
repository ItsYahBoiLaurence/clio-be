import base64
import hashlib
import hmac
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert, select, update
from sqlalchemy.pool import StaticPool

from app import uploads, processing, webhooks
from app.auth import AuthenticatedUser, require_auth
from app.config import Settings
from app.main import create_app

REAL_RESOLVE_ADDRESSES = webhooks.resolve_addresses


class WebhookTests(unittest.TestCase):
    def test_local_testing_policy_and_switch_off(self):
        self.settings.webhook_testing = True
        self.settings.webhook_allowed_hosts += ["localhost", "127.0.0.1", "::1", "host.docker.internal", "10.0.0.1"]
        for host in ("localhost", "127.0.0.1", "[::1]", "host.docker.internal"):
            with self.subTest(host=host):
                webhooks.destination(f"http://{host}:9000/hook", resolve=False)
        for url in ("http://10.0.0.1:9000/", "http://receiver.example:9000/", "http://evil.example/", "http://localhost:0/", "http://localhost/#fragment"):
            with self.assertRaises(ValueError):
                webhooks.destination(url, resolve=False)
        with patch("app.webhooks.resolve_addresses", return_value={"10.0.0.2"}):
            self.assertEqual(webhooks.destination("http://host.docker.internal:9000/")[1], "10.0.0.2")
            with self.assertRaises(ValueError):
                webhooks.destination("https://receiver.example/")
        self.settings.webhook_testing = False
        with self.assertRaises(ValueError):
            webhooks.destination("http://localhost:9000/")

    def test_local_http_delivery_with_real_signature_verification(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from scripts.webhook_receiver import verify
        self.settings.webhook_testing = True
        self.settings.webhook_allowed_hosts.append("127.0.0.1")
        received = []
        secret = None
        class Receiver(BaseHTTPRequestHandler):
            def do_POST(handler):
                received.append(verify(secret, handler.headers, handler.rfile.read(int(handler.headers["Content-Length"]))))
                handler.send_response(204)
                handler.end_headers()
            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Receiver)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with TestClient(self.app) as client:
                result = client.post("/webhooks/subscriptions", json={"event_type": webhooks.EVENT_TYPE, "callback_url": f"http://127.0.0.1:{server.server_port}/hook"})
                self.assertEqual(result.status_code, 201)
                secret = result.json()["signing_secret"]
                self.assertTrue(client.get("/webhooks/options").json()["testing"])
                self.ready()
            with patch("app.webhooks.resolve_addresses", wraps=REAL_RESOLVE_ADDRESSES):
                webhooks.deliver(webhooks.claim())
            self.assertEqual(len(received), 1)
            with self.db.connect() as conn:
                self.assertEqual(conn.execute(select(webhooks.deliveries.c.status)).scalar_one(), "Delivered")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_testing_setting_boolean_values(self):
        for value, expected in (("on", True), ("off", False), ("true", True), ("false", False)):
            settings = Settings(_env_file=None, clerk_secret_key="test", clerk_issuer_url="https://clerk.example", clerk_authorized_parties=["http://localhost:5173"], webhook_testing=value)
            self.assertEqual(settings.webhook_testing, expected)
        settings = Settings(_env_file=None, clerk_secret_key="test", clerk_issuer_url="https://clerk.example", clerk_authorized_parties=["http://localhost:5173"], webhook_allowed_hosts=["::1"], webhook_testing=False)
        self.assertFalse(settings.webhook_testing)

    def test_register_and_reactivate_do_not_resolve_or_contact_future_callback(self):
        with patch("app.webhooks.resolve_addresses", side_effect=webhooks.CallbackDNSUnavailable()) as resolver, patch("app.webhooks.http.client.HTTPSConnection") as connection, TestClient(self.app) as client:
            first = self.register(client)
            duplicate = self.register(client)
            self.assertEqual(first["id"], duplicate["id"])
            self.assertNotIn("signing_secret", duplicate)
            self.assertEqual(client.delete(f"/webhooks/subscriptions/{first['id']}").status_code, 204)
            reactivated = self.register(client)
            self.assertEqual(first["id"], reactivated["id"])
            self.assertNotEqual(first["signing_secret"], reactivated["signing_secret"])
            resolver.assert_not_called()
            connection.assert_not_called()

    def test_registration_rejects_prohibited_ip_literals_without_dns(self):
        addresses = ["127.0.0.1", "10.0.0.1", "169.254.169.254", "224.0.0.1", "::1", "::ffff:127.0.0.1"]
        self.settings.webhook_allowed_hosts.extend(addresses)
        with TestClient(self.app) as client, patch("app.webhooks.resolve_addresses") as resolver:
            for address in addresses:
                host = f"[{address}]" if ":" in address else address
                result = client.post("/webhooks/subscriptions", json={"event_type": webhooks.EVENT_TYPE, "callback_url": f"https://{host}/hook"})
                self.assertEqual(result.status_code, 422)
            resolver.assert_not_called()

    def test_missing_records_and_timeouts_are_classified_as_retryable_dns_errors(self):
        import dns.resolver
        for error in (dns.resolver.NXDOMAIN(), dns.resolver.NoAnswer(), dns.resolver.LifetimeTimeout()):
            with self.subTest(error=type(error).__name__), patch("app.webhooks.dns.resolver.resolve", side_effect=error), self.assertRaises(webhooks.CallbackDNSUnavailable):
                REAL_RESOLVE_ADDRESSES("receiver.example")

    def test_unresolved_delivery_retries_then_succeeds_once_dns_is_ready(self):
        with TestClient(self.app) as client:
            self.register(client)
            self.ready()
        first = webhooks.claim()
        with patch("app.webhooks.resolve_addresses", side_effect=webhooks.CallbackDNSUnavailable()), patch("app.webhooks.http.client.HTTPSConnection") as connection:
            webhooks.deliver(first)
            connection.assert_not_called()
        with self.db.begin() as conn:
            row = conn.execute(select(webhooks.deliveries)).mappings().one()
            self.assertEqual(row["status"], "Pending")
            self.assertEqual(row["error"], "Callback hostname could not be resolved")
            self.assertIsNone(row["http_status"])
            conn.execute(update(webhooks.deliveries).values(available_at=uploads.now() - timedelta(seconds=1)))
        recovered = webhooks.claim()
        self.assertEqual(first["event_id"], recovered["event_id"])
        with patch("app.webhooks.http.client.HTTPSConnection") as connection:
            connection.return_value.getresponse.return_value.status = 204
            connection.return_value.getresponse.return_value.getheader.return_value = None
            webhooks.deliver(recovered)
            connection.return_value.request.assert_called_once()
        with self.db.connect() as conn:
            row = conn.execute(select(webhooks.deliveries)).mappings().one()
            self.assertEqual(row["status"], "Delivered")
            self.assertIsNone(row["error"])

    def test_dns_failure_becomes_failed_at_existing_attempt_limit(self):
        self.settings.webhook_max_attempts = 1
        with TestClient(self.app) as client:
            self.register(client)
            self.ready()
        with patch("app.webhooks.resolve_addresses", return_value=set()), patch("app.webhooks.http.client.HTTPSConnection") as connection:
            webhooks.deliver(webhooks.claim())
            connection.assert_not_called()
        with self.db.connect() as conn:
            row = conn.execute(select(webhooks.deliveries)).mappings().one()
            self.assertEqual(row["status"], "Failed")
            self.assertEqual(row["error"], "Callback hostname could not be resolved")

    def test_browser_options_pagination_and_event_metadata(self):
        with TestClient(self.app) as client:
            options = client.get("/webhooks/options")
            self.assertEqual(options.status_code, 200)
            self.assertEqual(options.json()["event_types"], [webhooks.EVENT_TYPE])
            self.assertNotIn("key", options.text)
            self.register(client)
            self.register(client, "second")
            self.assertTrue(client.get("/webhooks/subscriptions?limit=1").json()["has_more"])
            self.assertFalse(client.get("/webhooks/subscriptions?limit=1&offset=1").json()["has_more"])
            self.ready()
            sid = client.get("/webhooks/subscriptions").json()["items"][0]["id"]
            delivery = client.get(f"/webhooks/subscriptions/{sid}/deliveries").json()
            self.assertFalse(delivery["has_more"])
            self.assertEqual(delivery["items"][0]["event"]["data"]["file_id"], "video")
            preflight = client.options(f"/webhooks/subscriptions/{sid}", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "DELETE", "Access-Control-Request-Headers": "authorization"})
            self.assertEqual(preflight.status_code, 200)
            self.settings.webhooks_enabled = False
            self.assertFalse(client.get("/webhooks/options").json()["enabled"])
            self.assertEqual(client.get("/webhooks/subscriptions").status_code, 503)
            self.app.dependency_overrides.clear()
            self.assertEqual(client.get("/webhooks/options").status_code, 401)

    def setUp(self):
        self.db = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        uploads.metadata.create_all(self.db)
        self.settings = Settings(_env_file=None, clerk_secret_key="test", clerk_issuer_url="https://clerk.example", clerk_authorized_parties=["http://localhost:5173"], webhooks_enabled=True, webhook_encryption_key=Fernet.generate_key().decode(), webhook_allowed_hosts=["receiver.example"], b2_bucket="test")
        self.patches = [patch("app.uploads.engine", return_value=self.db), patch("app.uploads.get_settings", return_value=self.settings), patch("app.main.get_settings", return_value=self.settings), patch("app.cors.get_settings", return_value=self.settings), patch("app.webhooks.resolve_addresses", return_value={"8.8.8.8"}), patch("app.main.dispatch_webhooks", new=self.idle)]
        for p in self.patches:
            p.start()
        self.app = create_app()
        self.app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("owner", "session")
        at = uploads.now()
        self.row = dict(id="submission", owner="owner", request_key="key", fingerprint="f", kind="videos", status="Saved", created_at=at, activity_at=at, payload={"title": "Meeting", "files": [{"id": "video", "key": "original", "stored": True}]})
        with self.db.begin() as conn:
            conn.execute(insert(uploads.submissions).values(**self.row))
            processing.enqueue(conn, self.row)

    async def idle(self):
        import asyncio
        await asyncio.Event().wait()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.db.dispose()

    def register(self, client, suffix="one"):
        result = client.post("/webhooks/subscriptions", json={"event_type": webhooks.EVENT_TYPE, "callback_url": "https://receiver.example/" + suffix})
        self.assertIn(result.status_code, (200, 201), result.text)
        return result.json()

    def ready(self):
        run = processing.claim()
        processing.checkpoint(run, status="Ready", payload={"artifacts": {"json": "final.json", "txt": "final.txt"}}, lease_until=None)
        return run

    def test_owner_registration_and_secret_redaction(self):
        with TestClient(self.app) as client:
            created = self.register(client)
            self.assertTrue(created["signing_secret"].startswith("whsec_"))
            self.assertNotIn("signing_secret", self.register(client))
            self.assertNotIn(created["signing_secret"], client.get("/webhooks/subscriptions").text)
            self.app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("other", "s")
            self.assertEqual(client.get("/webhooks/subscriptions").json()["items"], [])
            self.assertEqual(client.delete("/webhooks/subscriptions/" + created["id"]).status_code, 404)
            self.assertEqual(client.get(f"/webhooks/subscriptions/{created['id']}/deliveries").status_code, 404)
        with self.db.connect() as conn:
            encrypted = conn.execute(select(webhooks.subscriptions.c.secret)).scalar_one()
            self.assertNotIn(created["signing_secret"], encrypted)

    def test_authentication_and_validation(self):
        with TestClient(self.app) as client:
            for url in ("http://receiver.example/", "https://evil.example/", "https://user:pass@receiver.example/", "https://receiver.example:8000/", "https://receiver.example/#fragment"):
                self.assertEqual(client.post("/webhooks/subscriptions", json={"event_type": webhooks.EVENT_TYPE, "callback_url": url}).status_code, 422)
            self.assertEqual(client.post("/webhooks/subscriptions", json={"event_type": "unknown", "callback_url": "https://receiver.example/"}).status_code, 422)
            self.app.dependency_overrides.clear()
            self.assertEqual(client.get("/webhooks/subscriptions").status_code, 401)

    def test_atomic_fanout_and_no_backfill(self):
        with TestClient(self.app) as client:
            self.register(client)
            self.app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("other", "s")
            self.register(client, "two")
            run = self.ready()
            self.register(client, "late")
        with self.db.begin() as conn:
            saved = conn.execute(select(processing.runs)).mappings().one()
            webhooks.record_ready(conn, saved)
            self.assertEqual(len(conn.execute(select(webhooks.events)).all()), 1)
            self.assertEqual(len(conn.execute(select(webhooks.deliveries)).all()), 2)
            event = conn.execute(select(webhooks.events.c.payload)).scalar_one()
            self.assertEqual(event["data"]["transcript_id"], run["id"])
        # Independently complete both deliveries without parallel SQLite writes.
        first, second = webhooks.claim(), webhooks.claim()
        webhooks.deliver(first, lambda *a: (503, "120"))
        webhooks.deliver(second, lambda *a: (204, None))
        with self.db.connect() as conn:
            states = set(conn.execute(select(webhooks.deliveries.c.status)).scalars())
            self.assertEqual(states, {"Pending", "Delivered"})

    def test_ready_rollback_stale_lease_and_disabled(self):
        run = processing.claim()
        with patch("app.webhooks.record_ready", side_effect=RuntimeError("db unavailable")):
            with self.assertRaises(RuntimeError):
                processing.checkpoint(run, status="Ready")
        with self.db.connect() as conn:
            self.assertEqual(conn.execute(select(processing.runs.c.status)).scalar_one(), "Processing")
            self.assertEqual(len(conn.execute(select(webhooks.events)).all()), 0)
        with self.assertRaises(ValueError):
            processing.checkpoint(run, status="Ready")  # Missing final artifacts.
        with self.db.begin() as conn:
            conn.execute(update(processing.runs).values(lease_until=uploads.now() - timedelta(seconds=1)))
        with self.assertRaises(RuntimeError):
            processing.checkpoint(run, status="Ready")
        self.settings.webhooks_enabled = False
        recovered = processing.claim()
        processing.checkpoint(recovered, status="Ready")
        with self.db.connect() as conn:
            self.assertEqual(len(conn.execute(select(webhooks.events)).all()), 0)

    def test_recovery_cancel_retry_and_attempt_limit(self):
        with TestClient(self.app) as client:
            sub = self.register(client)
            self.ready()
            first = webhooks.claim()
            with self.db.begin() as conn:
                conn.execute(update(webhooks.deliveries).values(lease_until=uploads.now() - timedelta(seconds=1)))
            recovered = webhooks.claim()
            self.assertNotEqual(first["token"], recovered["token"])
            webhooks.deliver(first, lambda *a: (204, None))
            webhooks.deliver(recovered, lambda *a: (400, None))
            route = f"/webhooks/subscriptions/{sub['id']}/deliveries"
            self.assertEqual(client.get(route).json()["items"][0]["status"], "Failed")
            self.assertEqual(client.post(route + f"/{first['id']}/retry").json()["event_id"], first["event_id"])
            self.settings.webhook_max_attempts = 1
            job = webhooks.claim()
            webhooks.deliver(job, Mock(side_effect=TimeoutError()))
            self.assertEqual(client.get(route).json()["items"][0]["status"], "Failed")
            client.post(route + f"/{first['id']}/retry")
            in_flight = webhooks.claim()
            self.assertEqual(client.delete(f"/webhooks/subscriptions/{sub['id']}").status_code, 204)
            webhooks.deliver(in_flight, lambda *a: (204, None))
            self.assertEqual(client.get(route).json()["items"][0]["status"], "Cancelled")

    def test_signature_and_pinned_transport_no_redirect(self):
        secret = "whsec_" + base64.b64encode(b"x" * 32).decode()
        payload = {"event_id": "event", "text": "Filipino / English"}
        body, headers = webhooks.signed_headers(secret, payload, 123)
        expected = base64.b64encode(hmac.digest(b"x" * 32, b"event.123." + body, hashlib.sha256)).decode()
        self.assertEqual(headers["webhook-signature"], "v1," + expected)
        with patch("app.webhooks.http.client.HTTPSConnection") as factory, patch("app.webhooks.socket.create_connection") as connect:
            factory.return_value.getresponse.return_value.status = 302
            self.assertEqual(webhooks.send("https://receiver.example/path", secret, payload)[0], 302)
            connection = factory.return_value
            connection._create_connection(("receiver.example", 443), 10, None)
            self.assertEqual(connect.call_args.args[0], ("8.8.8.8", 443))
            self.assertEqual(factory.call_args.args[0], "receiver.example")
            self.assertEqual(connection.request.call_count, 1)
        for address in ("127.0.0.1", "169.254.169.254", "10.0.0.1", "::1", "224.0.0.1", "::ffff:127.0.0.1"):
            with patch("app.webhooks.resolve_addresses", return_value={address}), self.assertRaises(ValueError):
                webhooks.destination("https://receiver.example/")

    def test_completion_to_real_https_receiver(self):
        """Local TLS only: simulate public routing without contacting external hosts."""
        import ssl
        import socket
        import tempfile
        import threading
        from pathlib import Path
        from datetime import datetime, timezone
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        received = []
        class Receiver(BaseHTTPRequestHandler):
            def do_POST(handler):
                received.append((handler.path, dict(handler.headers), handler.rfile.read(int(handler.headers["Content-Length"]))))
                handler.send_response(204)
                handler.end_headers()

            def log_message(self, *args):
                pass

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "receiver.example")])
        at = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(at - timedelta(minutes=1))
                .not_valid_after(at + timedelta(hours=1)).add_extension(x509.SubjectAlternativeName([x509.DNSName("receiver.example")]), False)
                .sign(key, hashes.SHA256()))
        with tempfile.TemporaryDirectory() as directory:
            certpath, keypath = Path(directory) / "cert.pem", Path(directory) / "key.pem"
            certpath.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            keypath.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            server = HTTPServer(("127.0.0.1", 0), Receiver)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certpath, keypath)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            client_context = ssl.create_default_context(cafile=str(certpath))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            connect = socket.create_connection
            try:
                with TestClient(self.app) as client:
                    sub = self.register(client)
                    self.ready()
                job = webhooks.claim()
                with patch("app.webhooks.ssl.create_default_context", return_value=client_context), patch("app.webhooks.socket.create_connection", side_effect=lambda address, timeout, source: connect(server.server_address, timeout, source)):
                    webhooks.deliver(job)
                self.assertEqual(len(received), 1)
                path, headers, body = received[0]
                headers = {k.lower(): v for k, v in headers.items()}
                self.assertEqual(path, "/one")
                self.assertEqual(json.loads(body)["data"]["transcript_id"], job["payload"]["data"]["transcript_id"])
                signed = (headers["webhook-id"] + "." + headers["webhook-timestamp"] + ".").encode() + body
                expected = base64.b64encode(hmac.digest(base64.b64decode(sub["signing_secret"][6:]), signed, "sha256")).decode()
                self.assertTrue(hmac.compare_digest(headers["webhook-signature"], "v1," + expected))
                with self.db.connect() as conn:
                    self.assertEqual(conn.execute(select(webhooks.deliveries.c.status)).scalar_one(), "Delivered")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_dispatch_revalidates_dns_and_date_retry_after(self):
        from email.utils import format_datetime
        with TestClient(self.app) as client:
            self.register(client)
            self.ready()
        job = webhooks.claim()
        with patch("app.webhooks.resolve_addresses", return_value={"127.0.0.1"}), patch("app.webhooks.http.client.HTTPSConnection") as connection:
            webhooks.deliver(job)
            connection.assert_not_called()
        with self.db.begin() as conn:
            self.assertEqual(conn.execute(select(webhooks.deliveries.c.status)).scalar_one(), "Failed")
            conn.execute(update(webhooks.deliveries).values(status="Pending", attempts=0, available_at=uploads.now()))
        job = webhooks.claim()
        target = uploads.now() + timedelta(hours=2)
        webhooks.deliver(job, lambda *a: (429, format_datetime(target)))
        with self.db.connect() as conn:
            row = conn.execute(select(webhooks.deliveries)).mappings().one()
            self.assertEqual(row["status"], "Pending")
            self.assertGreaterEqual(row["available_at"].replace(tzinfo=target.tzinfo), target - timedelta(seconds=1))


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "Use compose.test.yaml")
class PostgreSQLWebhookTests(WebhookTests):
    def test_concurrent_registration_and_fanout_dispatch(self):
        with TestClient(self.app) as client:
            def register(_):
                return client.post("/webhooks/subscriptions", json={"event_type": webhooks.EVENT_TYPE, "callback_url": "https://receiver.example/same"})
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(register, range(2)))
            self.assertEqual(sorted(r.status_code for r in results), [200, 201])
            self.assertEqual(results[0].json()["id"], results[1].json()["id"])
            for index in range(6):
                self.register(client, str(index))
            self.ready()
        received = []
        def receiver(url, secret, payload):
            received.append((url, payload["event_id"]))
            return 204, None
        webhooks.dispatch_once(receiver)
        webhooks.dispatch_once(receiver)
        self.assertEqual(len(received), 7)
        self.assertEqual(len({url for url, _ in received}), 7)
        self.assertEqual(len({eid for _, eid in received}), 1)
        with self.db.connect() as conn:
            self.assertEqual(set(conn.execute(select(webhooks.deliveries.c.status)).scalars()), {"Delivered"})

    def setUp(self):
        from sqlalchemy.engine import make_url
        super().setUp()
        url = make_url(os.environ["TEST_DATABASE_URL"])
        if url.host != "pg-test" or url.database != "clio_test":
            raise RuntimeError("Disposable pg-test database required")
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

    def test_concurrent_delivery_claim_exclusion(self):
        with TestClient(self.app) as client:
            self.register(client)
            self.ready()
        with ThreadPoolExecutor(max_workers=2) as pool:
            claimed = list(pool.map(lambda _: webhooks.claim(), range(2)))
        self.assertEqual(sum(job is not None for job in claimed), 1)
