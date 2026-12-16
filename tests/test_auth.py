import json
import os
import time
import unittest
from unittest.mock import patch

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.auth import require_auth
from app.config import Settings, get_settings
from app.main import create_app


class AuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwk = jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key(), as_dict=True)
        cls.jwk.update(kid="test-key", alg="RS256")

    def setUp(self):
        # Never run maintenance against the developer's configured database/bucket.
        self.cleanup = patch("app.main.cleanup_expired")
        self.cleanup.start()
        self.addCleanup(self.cleanup.stop)
        self.env = patch.dict(os.environ, {
            "TRANSCRIPTION_ENABLED": "false",
            "WEBHOOKS_ENABLED": "false",
            "CLERK_SECRET_KEY": "sk_test_fake",
            "CLERK_ISSUER_URL": "https://test.clerk.accounts.dev",
            "CLERK_AUTHORIZED_PARTIES": '["http://localhost:3000"]',
            "CORS_ALLOWED_ORIGINS": '["http://localhost:3000"]',
        })
        self.env.start()
        get_settings.cache_clear()
        self.fetch = patch(
            "clerk_backend_api.security.verifytoken._fetch_jwks_async",
            return_value={"keys": [self.jwk]},
        )
        self.fetch.start()
        # Clear the SDK cache so tests remain isolated, including outage tests.
        import clerk_backend_api.security.verifytoken as verifier
        self.cache = patch.object(verifier, "__jwkcache", verifier.Cache())
        self.cache.start()
        self.client = TestClient(create_app())
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.cache.stop()
        self.fetch.stop()
        self.env.stop()
        get_settings.cache_clear()

    def token(self, changes=None, remove=(), key=None):
        now = int(time.time())
        claims = dict(sub="user_test", sid="sess_test", exp=now + 60,
                      iat=now, nbf=now - 1, iss="https://test.clerk.accounts.dev",
                      azp="http://localhost:3000")
        claims.update(changes or {})
        for field in remove:
            claims.pop(field, None)
        return jwt.encode(claims, key or self.key, algorithm="RS256",
                          headers={"kid": "test-key"})

    def request(self, token):
        return self.client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})

    def test_health_is_public(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_valid_token_returns_only_identity(self):
        response = self.request(self.token())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": "user_test"})

    def test_cors_preflight_allows_bearer_header_without_authentication(self):
        with patch("app.auth.authenticate_request_async") as verify:
            response = self.client.options("/auth/me", headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization,content-type",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["access-control-allow-origin"], "http://localhost:3000")
        self.assertIn("authorization", response.headers["access-control-allow-headers"].lower())
        self.assertNotIn("access-control-allow-credentials", response.headers)
        verify.assert_not_called()

    def test_cors_preflight_rejects_untrusted_origins_methods_and_headers(self):
        for changes in (
            {"Origin": "https://untrusted.example"},
            {"Access-Control-Request-Method": "PUT"},
            {"Access-Control-Request-Headers": "X-Unapproved-Header"},
        ):
            headers = {
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization",
                **changes,
            }
            with self.subTest(changes=changes):
                response = self.client.options("/auth/me", headers=headers)
                self.assertEqual(response.status_code, 400)
                if "Origin" in changes:
                    self.assertNotIn("access-control-allow-origin", response.headers)

    def test_localhost_and_loopback_support_preflight_and_clerk_tokens(self):
        origins = ["http://127.0.0.1:5173", "http://localhost:5173"]
        with patch.dict(os.environ, {"CLERK_AUTHORIZED_PARTIES": json.dumps(origins)}):
            os.environ.pop("CORS_ALLOWED_ORIGINS", None)
            get_settings.cache_clear()
            with patch("app.config.Settings", side_effect=lambda: Settings(_env_file=None)):
                with TestClient(create_app()) as client:
                    for origin in origins:
                        with self.subTest(origin=origin):
                            preflight = client.options("/auth/me", headers={
                                "Origin": origin,
                                "Access-Control-Request-Method": "GET",
                                "Access-Control-Request-Headers": "authorization",
                            })
                            self.assertEqual(preflight.status_code, 200)
                            self.assertEqual(preflight.headers["access-control-allow-origin"], origin)
                            response = client.get("/auth/me", headers={
                                "Origin": origin,
                                "Authorization": f"Bearer {self.token({'azp': origin})}",
                            })
                            self.assertEqual(response.status_code, 200)
                            self.assertEqual(response.json(), {"user_id": "user_test"})
                            self.assertEqual(response.headers["access-control-allow-origin"], origin)

    def test_browser_can_read_authenticated_and_rejected_responses(self):
        origin = "http://localhost:3000"
        response = self.client.get("/auth/me", headers={"Origin": origin})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["access-control-allow-origin"], origin)
        response = self.client.get("/auth/me", headers={
            "Origin": origin, "Authorization": f"Bearer {self.token()}",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user_id": "user_test"})
        self.assertEqual(response.headers["access-control-allow-origin"], origin)

    def test_browser_can_read_authentication_service_failure(self):
        with patch("app.auth.authenticate_request_async", side_effect=httpx.ConnectError("down")):
            response = self.client.get("/auth/me", headers={
                "Origin": "http://localhost:3000", "Authorization": f"Bearer {self.token()}",
            })
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["access-control-allow-origin"], "http://localhost:3000")

    def test_cors_defaults_to_authorized_parties_and_can_be_configured_separately(self):
        for cors_origins, expected in (
            (None, "http://localhost:3000"),
            ('["https://frontend.example"]', "https://frontend.example"),
        ):
            with self.subTest(cors_origins=cors_origins):
                # An empty environment value would be invalid JSON, so remove it for fallback.
                os.environ.pop("CORS_ALLOWED_ORIGINS", None)
                if cors_origins is not None:
                    os.environ["CORS_ALLOWED_ORIGINS"] = cors_origins
                get_settings.cache_clear()
                with patch("app.config.Settings", side_effect=lambda: Settings(_env_file=None)):
                    with TestClient(create_app()) as client:
                        response = client.options("/auth/me", headers={
                            "Origin": expected, "Access-Control-Request-Method": "GET",
                            "Access-Control-Request-Headers": "Authorization",
                        })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["access-control-allow-origin"], expected)

    def test_missing_malformed_and_cookie_only_credentials(self):
        headers = [{}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer"},
                   {"Authorization": "Bearer a b"}, {"Cookie": f"__session={self.token()}"}]
        for header in headers:
            with self.subTest(header_type=list(header)):
                response = self.client.get("/auth/me", headers=header)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["www-authenticate"], "Bearer")

    def test_invalid_claims_and_tokens(self):
        now = int(time.time())
        cases = [self.token({"exp": now - 60}), self.token({"nbf": now + 60}),
                 self.token({"iat": now + 60}), self.token({"iss": "https://other.example"}),
                 self.token({"azp": "https://other.example"}), self.token({"sub": ""}),
                 self.token({"sid": ""}), self.token({"exp": True}),
                 "not-a-jwt", "m2m_invalid", "ak_invalid", "oat_invalid"]
        cases += [self.token(remove=[name]) for name in ("sub", "sid", "iss", "exp", "azp")]
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cases.append(self.token(key=other_key))
        for index, token in enumerate(cases):
            with self.subTest(case=index):
                self.assertEqual(self.request(token).status_code, 401)

    def test_router_protection_and_failure_does_not_run_handler(self):
        executed = []
        router = APIRouter(dependencies=[Depends(require_auth)])

        @router.get("/protected")
        async def protected():
            executed.append(True)
            return {"ok": True}

        test_app = FastAPI()
        test_app.include_router(router)
        with TestClient(test_app) as client:
            self.assertEqual(client.get("/protected").status_code, 401)
            with patch("app.auth.authenticate_request_async", side_effect=httpx.ConnectError("down")):
                response = client.get("/protected", headers={"Authorization": f"Bearer {self.token()}"})
                self.assertEqual(response.status_code, 503)
            self.assertEqual(executed, [])
            self.assertEqual(client.get("/protected", headers={"Authorization": f"Bearer {self.token()}"}).status_code, 200)
            self.assertEqual(executed, [True])

    def test_jwks_outage(self):
        from clerk_backend_api.security.types import TokenVerificationError, TokenVerificationErrorReason
        with patch("clerk_backend_api.security.verifytoken._fetch_jwks_async",
                   side_effect=TokenVerificationError(TokenVerificationErrorReason.JWK_FAILED_TO_LOAD)):
            response = self.request(self.token())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "Authentication service unavailable"})

    def test_openapi(self):
        schema = self.client.get("/openapi.json").json()
        self.assertEqual(schema["components"]["securitySchemes"]["ClerkSession"]["scheme"], "bearer")
        self.assertIn("security", schema["paths"]["/auth/me"]["get"])
        self.assertNotIn("security", schema["paths"]["/health"]["get"])
        self.assertEqual(schema["components"]["schemas"]["CurrentUserResponse"]["required"], ["user_id"])

    def test_configuration(self):
        for updates in ({"clerk_authorized_parties": []}, {"clerk_secret_key": ""},
                        {"clerk_issuer_url": "http://unsafe.example"},
                        {"cors_allowed_origins": []}, {"cors_allowed_origins": ["*"]},
                        {"cors_allowed_origins": ["https://frontend.example/path"]},
                        {"cors_allowed_origins": ["https://frontend.example/"]},
                        {"cors_allowed_origins": ["https://user:password@frontend.example"]}):
            with self.subTest(fields=list(updates)), self.assertRaises(ValidationError):
                Settings(_env_file=None, **updates)
        with patch.dict(os.environ, {}, clear=True):
            get_settings.cache_clear()
            with patch("app.config.Settings", side_effect=lambda: Settings(_env_file=None)):
                with self.assertRaises(ValidationError):
                    with TestClient(create_app()):
                        pass


if __name__ == "__main__":
    unittest.main()
