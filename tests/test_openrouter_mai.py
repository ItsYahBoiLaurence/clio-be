import json
import tempfile
import unittest
import wave
from pathlib import Path

import httpx

from app.config import Settings
from app.providers.openrouter_mai import OpenRouterMAI, retry_delay, validate_result
from app.transcription_errors import PermanentProviderError, RetryableProviderError


class OpenRouterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "audio.wav"
        with wave.open(str(self.path), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b"\0\0" * 16000)
        self.settings = Settings(_env_file=None, clerk_secret_key="test", clerk_issuer_url="https://clerk.example", clerk_authorized_parties=["http://localhost:5173"], openrouter_api_key="test-only")

    def tearDown(self):
        self.directory.cleanup()

    def test_request_and_multilingual_response(self):
        def handle(request):
            data = json.loads(request.content)
            self.assertEqual(request.headers["Authorization"], "Bearer test-only")
            self.assertEqual(data["model"], "microsoft/mai-transcribe-2.5")
            self.assertNotIn("language", data)
            self.assertEqual(data["provider"]["options"]["azure"]["enhancedMode"]["modelOptions"]["transcribeStyle"], "clean")
            return httpx.Response(200, headers={"X-Generation-Id": "test-id"}, json={"text": "Hello, kumusta?", "segments": [{"start": 0, "end": 1, "text": "Hello, kumusta?", "speaker": 0}], "words": [{"start": 0, "end": 1, "word": "kumusta", "speaker": 0}]})
        result = OpenRouterMAI(self.settings, httpx.MockTransport(handle)).transcribe(self.path)
        self.assertEqual(result["generation_id"], "test-id")
        self.assertEqual(result["words"][0]["word"], "kumusta")

    def test_verbatim_and_vocabulary(self):
        self.settings.transcription_style = "verbatim"
        self.settings.transcription_phrases = ["Clio"]
        def handle(request):
            azure = json.loads(request.content)["provider"]["options"]["azure"]
            self.assertEqual(azure["phraseList"]["phrases"], ["Clio"])
            self.assertEqual(azure["enhancedMode"]["modelOptions"]["transcribeStyle"], "verbatim")
            return httpx.Response(200, json={"text": ""})
        self.assertEqual(OpenRouterMAI(self.settings, httpx.MockTransport(handle)).transcribe(self.path)["segments"], [])

    def test_errors_are_classified_without_response_body(self):
        for status in (400, 401, 402, 403, 413, 429, 503):
            with self.subTest(status=status):
                adapter = OpenRouterMAI(self.settings, httpx.MockTransport(lambda request: httpx.Response(status, headers={"Retry-After": "120"}, text="secret-provider-body")))
                error = RetryableProviderError if status in (429, 503) else PermanentProviderError
                with self.assertRaises(error) as raised:
                    adapter.transcribe(self.path)
                self.assertNotIn("secret-provider-body", str(raised.exception))
                if status == 429:
                    self.assertEqual(raised.exception.retry_after, 120)

    def test_invalid_response_and_timeout(self):
        for data in ({"text": "speech"}, {"text": "speech", "segments": [{"start": -1, "end": 1, "text": "bad"}]}):
            with self.assertRaises(RetryableProviderError):
                validate_result(data, 1)
        def timeout(request):
            raise httpx.ReadTimeout("sensitive", request=request)
        with self.assertRaises(RetryableProviderError):
            OpenRouterMAI(self.settings, httpx.MockTransport(timeout)).transcribe(self.path)
        self.assertEqual(retry_delay("nan"), 30)

    def test_missing_key_and_size_budget(self):
        self.settings.openrouter_api_key = None
        with self.assertRaises(PermanentProviderError):
            OpenRouterMAI(self.settings).validate_configuration()
