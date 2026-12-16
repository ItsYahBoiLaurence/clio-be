"""OpenRouter MAI transcription. All requests stay inside the worker."""
import base64
import json
import math
import wave
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from app.config import get_settings
from app.transcription_errors import PermanentMediaError, PermanentProviderError, RetryableProviderError

ENDPOINT = "https://openrouter.ai/api/v1/audio/transcriptions"
MAX_REQUEST_BYTES = 20_000_000


def retry_delay(value):
    try:
        seconds = float(value)
        return max(1, seconds) if math.isfinite(seconds) else 30
    except (ValueError, TypeError):
        try:
            return max(1, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 30


def validate_result(data, duration):
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        raise RetryableProviderError()
    segments = data.get("segments", [])
    words = data.get("words", [])
    if not isinstance(segments, list) or not isinstance(words, list) or data["text"].strip() and not segments:
        raise RetryableProviderError()
    for items, field in ((segments, "text"), (words, "word")):
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get(field), str):
                raise RetryableProviderError()
            start, end = item.get("start"), item.get("end")
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in (start, end)) or not 0 <= start <= end <= duration + 1:
                raise RetryableProviderError()
            speaker = item.get("speaker")
            if speaker is not None and (isinstance(speaker, bool) or not isinstance(speaker, (str, int))):
                raise RetryableProviderError()
    return {**data, "segments": segments, "words": words}


class OpenRouterMAI:
    name = "openrouter"
    model = "microsoft/mai-transcribe-2.5"

    def __init__(self, settings=None, transport=None):
        self.settings = settings or get_settings()
        self.transport = transport
        self.configuration = {"provider": self.name, "model": self.model, "language": "auto", "style": self.settings.transcription_style, "phrases": self.settings.transcription_phrases, "format": "wav-16000-mono-pcm16"}

    def validate_configuration(self):
        key = self.settings.openrouter_api_key
        if key is None or not key.get_secret_value().strip():
            raise PermanentProviderError("Set OPENROUTER_API_KEY in the backend environment.")

    def transcribe(self, path):
        self.validate_configuration()
        # Bound allocations before base64 encoding and JSON serialization.
        if path.stat().st_size > 14_900_000:
            raise PermanentProviderError("Audio chunk exceeds the request budget. Use smaller chunks.")
        try:
            with wave.open(str(path)) as wav:
                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                    raise PermanentMediaError()
                duration = wav.getnframes() / wav.getframerate()
        except (wave.Error, EOFError):
            raise PermanentMediaError() from None
        azure = {"diarization": {"enabled": True}, "enhancedMode": {"modelOptions": {"transcribeStyle": self.settings.transcription_style}}}
        if self.settings.transcription_phrases:
            azure["phraseList"] = {"phrases": self.settings.transcription_phrases}
        payload = {"model": self.model, "input_audio": {"data": base64.b64encode(path.read_bytes()).decode("ascii"), "format": "wav"}, "response_format": "verbose_json", "timestamp_granularities": ["segment", "word"], "provider": {"only": ["azure"], "allow_fallbacks": False, "options": {"azure": azure}}}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if len(body) >= MAX_REQUEST_BYTES:
            raise PermanentProviderError("Audio chunk exceeds the request budget. Use smaller chunks.")
        try:
            # A client per call avoids shared mutable sessions across worker threads.
            with httpx.Client(timeout=httpx.Timeout(90, connect=10, write=30, pool=10), transport=self.transport, follow_redirects=False) as client:
                response = client.post(ENDPOINT, headers={"Authorization": "Bearer " + self.settings.openrouter_api_key.get_secret_value(), "Content-Type": "application/json"}, content=body)
        except httpx.RequestError:
            raise RetryableProviderError() from None
        if response.status_code in {408, 429} or response.status_code >= 500:
            raise RetryableProviderError(retry_delay(response.headers.get("Retry-After")))
        if response.status_code != 200:
            raise PermanentProviderError("Transcription provider rejected the request. Check credentials, credits and request settings.")
        try:
            data = validate_result(response.json(), duration)
        except (ValueError, TypeError):
            raise RetryableProviderError() from None
        data["generation_id"] = response.headers.get("X-Generation-Id")
        return data


def create_adapter():
    return OpenRouterMAI()
