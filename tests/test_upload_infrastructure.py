import unittest
from types import SimpleNamespace
from unittest.mock import patch

from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError, ProgrammingError

from app.auth import AuthenticatedUser, require_auth
from app.config import Settings
from app.diagnostics import log_infrastructure_error
from app.main import create_app
from app.uploads import engine


class InfrastructureTests(unittest.TestCase):
    def tearDown(self):
        engine.cache_clear()

    def test_pooler_disables_prepared_statements_and_keeps_url_options(self):
        engine.cache_clear()
        settings = SimpleNamespace(database_url=SecretStr(
            "postgresql://user:password@db.example:6543/postgres?sslmode=require"))
        with patch("app.uploads.get_settings", return_value=settings), patch("app.uploads.create_engine") as create:
            engine()
        args, kwargs = create.call_args
        self.assertTrue(args[0].startswith("postgresql+psycopg://"))
        self.assertTrue(args[0].endswith("?sslmode=require"))
        self.assertEqual(kwargs["connect_args"], {"connect_timeout": 10, "prepare_threshold": None})
        self.assertTrue(kwargs["hide_parameters"])

    def test_logs_only_operation_exception_and_safe_service_code(self):
        failures = [
            ClientError({"Error": {"Code": "NoSuchBucket", "Message": "secret-storage-key"}}, "ListMultipartUploads"),
            ProgrammingError("secret-sql", {"password": "secret-password"}, Exception("secret-dsn")),
            EndpointConnectionError(endpoint_url="https://storage.example?secret-signature"),
        ]
        with self.assertLogs("clio.infrastructure", level="WARNING") as captured:
            for failure in failures:
                log_infrastructure_error("/submissions/{sid}/files/{fid}/parts", failure)
        output = "\n".join(captured.output)
        self.assertIn("NoSuchBucket", output)
        self.assertIn("ProgrammingError", output)
        self.assertNotIn("secret", output)
        self.assertNotIn("storage.example", output)

    def test_database_and_storage_errors_keep_503_contract_and_cors(self):
        settings = Settings(_env_file=None, clerk_secret_key="sk_test_fake",
                            clerk_issuer_url="https://clerk.example",
                            clerk_authorized_parties=["http://localhost:5173"])
        with patch("app.main.get_settings", return_value=settings), patch("app.cors.get_settings", return_value=settings), patch("app.main.cleanup_expired") as cleanup:
            app = create_app()
            app.dependency_overrides[require_auth] = lambda: AuthenticatedUser("test-user", "test-session")
            failures = [
                OperationalError("secret-sql", {}, Exception("secret-password")),
                ProgrammingError("secret-sql", {}, Exception("secret-dsn")),
                ClientError({"Error": {"Code": "NoSuchBucket", "Message": "secret-storage-key"}}, "ListMultipartUploads"),
                EndpointConnectionError(endpoint_url="https://storage.example?secret-signature"),
            ]
            with TestClient(app) as client:
                for failure in failures:
                    with self.subTest(error=type(failure).__name__), patch("app.uploads.create_submission", side_effect=failure), self.assertLogs("clio.infrastructure", level="WARNING") as captured:
                        response = client.post("/submissions/documents", headers={"Origin": "http://localhost:5173", "Idempotency-Key": "test"}, json={"title": "Test", "files": [{"filename": "test.txt", "size_bytes": 1}]})
                        self.assertEqual(response.status_code, 503)
                        self.assertIn("detail", response.json())
                        self.assertEqual(response.headers["access-control-allow-origin"], "http://localhost:5173")
                        self.assertNotIn("secret", response.text + "\n".join(captured.output))
            cleanup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
