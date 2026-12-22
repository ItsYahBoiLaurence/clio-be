import base64
import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.main import create_app


class FathomWebhookTests(unittest.TestCase):
    path = "/integrations/fathom/webhook"
    key = b"fathom-test-only-signing-key"
    secret = "whsec_" + base64.b64encode(key).decode()

    def settings(self, **updates):
        return Settings(
            _env_file=None,
            clerk_secret_key="test",
            clerk_issuer_url="https://clerk.example",
            clerk_authorized_parties=["http://localhost:5173"],
            **updates,
        )

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.config = self.settings(fathom_webhook_secret=self.secret)
        for target in ("app.main.get_settings", "app.cors.get_settings", "app.fathom.get_settings"):
            self.enterContext(patch(target, return_value=self.config))
        self.log = self.enterContext(patch("app.fathom.logger"))
        self.receipt = {"submission_id": "submission", "run_id": "run"}
        self.accept = self.enterContext(patch("app.fathom.accept", return_value=self.receipt))
        self.effects = [self.enterContext(patch(target)) for target in (
            "app.uploads.engine", "app.uploads.storage", "app.processing.enqueue",
            "app.auth.authenticate_request_async",
        )]
        self.client = self.enterContext(TestClient(create_app()))

    def tearDown(self):
        for effect in self.effects:
            effect.assert_not_called()

    def headers(self, body, *, timestamp=None, webhook_id="msg_fathom_test", key=None):
        timestamp = str(int(time.time()) if timestamp is None else timestamp)
        message = f"{webhook_id}.{timestamp}.".encode() + body
        signature = base64.b64encode(hmac.digest(key or self.key, message, hashlib.sha256)).decode()
        return {"webhook-id": webhook_id, "webhook-timestamp": timestamp,
                "webhook-signature": "v1," + signature, "Content-Type": "application/json"}

    def test_verified_raw_utf8_payload_is_committed_and_acknowledged_without_logging_content(self):
        body = ('{ "title": "Kumusta, José", "transcript": [{"text":"Hello\\nworld"}], '
                '"future_field": {"anything": true} }').encode()
        headers = self.headers(body)
        headers.update({"Authorization": "Bearer do-not-log", "X-Api-Key": "do-not-log-either"})
        response = self.client.post(self.path, content=body, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "received", **self.receipt})
        self.accept.assert_called_once_with(json.loads(body), "msg_fathom_test")
        self.log.info.assert_called_once()
        message, webhook_id, sid, rid = self.log.info.call_args.args
        self.assertIn("Fathom meeting accepted", message)
        self.assertEqual(json.loads(webhook_id), "msg_fathom_test")
        self.assertEqual((sid, rid), ("submission", "run"))
        self.assertNotIn("transcript", str(self.log.mock_calls))
        self.assertNotIn("do-not-log", str(self.log.mock_calls))
        self.assertNotIn(self.secret, str(self.log.mock_calls))

    def test_disabled_receiver_does_not_log(self):
        self.config.fathom_webhook_secret = None
        response = self.client.post(self.path, json={"title": "private"})
        self.assertEqual(response.status_code, 503)
        self.log.info.assert_not_called()

    def test_missing_or_invalid_signature_headers_do_not_log(self):
        body = b'{"title":"private"}'
        good = self.headers(body)
        cases = [{}]
        cases += [{name: value for name, value in good.items() if name != missing}
                  for missing in ("webhook-id", "webhook-timestamp", "webhook-signature")]
        cases += [{**good, "webhook-signature": signature} for signature in (
            "", "v1,invalid", "v2,invalid", "invalid", "v1,é",
        )]
        cases += [{**good, "webhook-timestamp": stamp} for stamp in ("", "bad", "1.5", "9" * 500)]
        for headers in cases:
            with self.subTest(headers=list(headers)):
                # Exercise non-ASCII header input using raw bytes.
                headers = {k: v.encode("utf-8") for k, v in headers.items()}
                response = self.client.post(self.path, content=body, headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertNotIn("private", response.text)
        self.log.info.assert_not_called()

    def test_altered_body_id_timestamp_or_wrong_key_is_rejected(self):
        body = b'{"title":"private"}'
        good = self.headers(body)
        for sent_body, headers in (
            (body + b" ", good),
            (body, {**good, "webhook-id": "msg_changed"}),
            (body, {**good, "webhook-timestamp": str(int(good["webhook-timestamp"]) + 1)}),
            (body, self.headers(body, key=b"wrong-key")),
        ):
            with self.subTest(sent_body=sent_body):
                self.assertEqual(self.client.post(self.path, content=sent_body, headers=headers).status_code, 401)
        self.log.info.assert_not_called()

    def test_old_and_future_signatures_are_rejected(self):
        body = b"{}"
        for offset in (-301, 301):
            with self.subTest(offset=offset), patch("app.fathom.time.time", return_value=2_000_000_000):
                headers = self.headers(body, timestamp=2_000_000_000 + offset)
                self.assertEqual(self.client.post(self.path, content=body, headers=headers).status_code, 401)
        self.log.info.assert_not_called()

    def test_multiple_signatures_and_case_insensitive_headers(self):
        body = b"{}"
        headers = self.headers(body)
        headers["webhook-signature"] = "v2,unknown v1,invalid " + headers["webhook-signature"]
        headers = {name.title(): value for name, value in headers.items()}
        self.assertEqual(self.client.post(self.path, content=body, headers=headers).status_code, 200)

    def test_signed_invalid_json_utf8_and_non_objects_are_rejected_without_logging(self):
        for body in (b"not-json", b"{", b'"text"', b"[]", b"null", b"true", b"42", b'{"x":"\xff"}', b'{"x":NaN}'):
            with self.subTest(body=body):
                response = self.client.post(self.path, content=body, headers=self.headers(body))
                self.assertEqual(response.status_code, 400)
        self.log.info.assert_not_called()

    def test_oversized_stream_without_content_length_is_rejected_without_logging(self):
        self.config.fathom_webhook_max_bytes = 8
        body = b'{"title":"private"}'
        response = self.client.post(self.path, content=iter([body[:5], body[5:]]), headers=self.headers(body))
        self.assertNotIn("content-length", response.request.headers)
        self.assertEqual(response.status_code, 413)
        self.log.info.assert_not_called()

    def test_exact_size_limit_is_accepted(self):
        body = b"{}"
        self.config.fathom_webhook_max_bytes = len(body)
        self.assertEqual(self.client.post(self.path, content=body, headers=self.headers(body)).status_code, 200)

    def test_retries_acknowledge_the_committed_receipt(self):
        body = b"{}"
        headers = self.headers(body)
        for _ in range(2):
            self.assertEqual(self.client.post(self.path, content=body, headers=headers).status_code, 200)
        self.assertEqual(self.log.info.call_count, 2)

    def test_commit_failure_is_not_acknowledged(self):
        from sqlalchemy.exc import OperationalError
        self.accept.side_effect = OperationalError("commit", {}, Exception("private database error"))
        body = b"{}"
        response = self.client.post(self.path, content=body, headers=self.headers(body))
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private database error", response.text)
        self.log.info.assert_not_called()

    def test_configuration_is_optional_validated_and_masks_secret(self):
        self.assertIsNone(self.settings().fathom_webhook_secret)
        for blank in ("", "   "):
            self.assertIsNone(self.settings(fathom_webhook_secret=blank).fathom_webhook_secret)
        self.assertNotIn(self.secret, repr(self.config))
        for invalid in ("not-a-secret", "whsec_", "whsec_%%%", "whsec_YQ"):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError) as error:
                self.settings(fathom_webhook_secret=invalid)
            self.assertNotIn(invalid, str(error.exception))
        with self.assertRaises(ValidationError):
            self.settings(fathom_webhook_max_bytes=0)
        with patch.dict(os.environ, {"FATHOM_WEBHOOK_SECRET": self.secret}):
            self.assertEqual(self.settings().fathom_webhook_secret.get_secret_value(), self.secret)

    def test_route_contract_documents_signature_authentication(self):
        route = self.client.get("/openapi.json").json()["paths"][self.path]["post"]
        self.assertNotIn("security", route)
        for status in ("200", "400", "401", "413", "503"):
            self.assertIn(status, route["responses"])
        self.assertIn("webhook-signature", route["description"])


if __name__ == "__main__":
    unittest.main()
