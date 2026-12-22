"""Run with python -m app.worker after installing a verified provider adapter."""
import importlib
import json
import logging
import math
import random
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from pathlib import Path

from app import uploads
from app.processing import checkpoint, claim
from app.transcription_errors import PermanentMediaError, PermanentProviderError, RetryableProviderError

log = logging.getLogger("clio.worker")


def normalize(result, offset, duration, index):
    """Adapter returns chunk-relative seconds; speakers are scoped to the chunk."""
    segments = []
    for s in result["segments"]:
        start, end = float(s["start"]), float(s["end"])
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start <= end <= duration + 1):
            raise ValueError("Invalid transcript timestamps")
        if not isinstance(s["text"], str) or s.get("speaker") is not None and not isinstance(s["speaker"], (str, int)):
            raise ValueError("Invalid transcript segment")
        segments.append({"start": start + offset, "end": end + offset, "text": s["text"], "speaker": None if s.get("speaker") is None else f"chunk-{index + 1}:speaker-{s['speaker']}", "chunk": index})
    return sorted(segments, key=lambda s: s["start"])


def execute(run, adapter):
    stop = threading.Event()
    lost = threading.Event()

    def heartbeat():
        while not stop.wait(15):
            try:
                checkpoint(run, lease_until=uploads.now() + timedelta(seconds=90))
            except Exception:
                lost.set()
                return

    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    p = dict(run["payload"])
    source = run["source"]
    bucket = source["bucket"]

    def save(stage, **values):
        if lost.is_set():
            raise RuntimeError("Processing lease lost")
        checkpoint(run, stage=stage, payload=p, **values)

    def put(key, value, content_type):
        s3.put_object(Bucket=bucket, Key=key, Body=value, ContentType=content_type)

    try:
        s3 = uploads.storage()
        configuration = getattr(adapter, "configuration", {"provider": adapter.name, "model": adapter.model})
        if p.get("configuration") != configuration and p.get("chunks"):
            raise PermanentProviderError("Provider settings changed. Restore the original settings to resume this recording.")
        p["configuration"] = configuration
        if source.get("provider") == "fathom" and not source.get("key"):
            from app.fathom_ingestion import prepare
            with tempfile.TemporaryDirectory(prefix="clio-fathom-") as directory:
                source = prepare(run, p, s3, Path(directory), save)
            if source is None:
                return  # Generation is pending; PostgreSQL schedules the next poll.
        save("Downloading")
        with tempfile.TemporaryDirectory(prefix="clio-audio-") as directory:
            path = Path(directory)
            original = path / "original"
            params = {"Bucket": bucket, "Key": source["key"]}
            if source.get("version_id"):
                params["VersionId"] = source["version_id"]
            head = s3.head_object(**params)
            if head.get("ETag") != source.get("etag"):
                raise PermanentMediaError()
            body = s3.get_object(**params)["Body"]
            try:
                with original.open("wb") as target:
                    shutil.copyfileobj(body, target, length=1024 * 1024)
            finally:
                body.close()
            save("Extracting")
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(original)], capture_output=True, check=True, timeout=120)
            streams = [s for s in json.loads(probe.stdout)["streams"] if s["codec_type"] == "audio"]
            if not streams:
                raise PermanentMediaError()
            audio = next((s for s in streams if s.get("disposition", {}).get("default")), streams[0])
            chunk_seconds = p["chunk_seconds"]
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(original), "-map", f"0:{audio['index']}", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "segment", "-segment_time", str(chunk_seconds), "-reset_timestamps", "1", str(path / "%06d.wav")], capture_output=True, check=True, timeout=3600)
            chunks = sorted(path.glob("*.wav"))
            if not chunks:
                raise PermanentMediaError()
            p["total_chunks"] = len(chunks)
            save("Transcribing")
            completed = {c["index"]: c for c in p.get("chunks", [])}
            import wave
            timings = []
            offset = 0.0
            for filename in chunks:
                with wave.open(str(filename)) as wav:
                    duration = wav.getnframes() / wav.getframerate()
                timings.append((offset, duration))
                offset += duration

            def transcribe(index, filename):
                if lost.is_set():
                    raise RuntimeError("Processing lease lost")
                result = adapter.transcribe(filename)
                offset, duration = timings[index]
                return index, normalize(result, offset, duration, index), result

            remaining = [(i, filename) for i, filename in enumerate(chunks) if i not in completed]
            # Submit only two requests at a time, so throttling stops further work.
            for batch_start in range(0, len(remaining), 2):
                errors = []
                with ThreadPoolExecutor(max_workers=2) as executor:
                    pending = [executor.submit(transcribe, i, filename) for i, filename in remaining[batch_start:batch_start + 2]]
                    for future in as_completed(pending):
                        try:
                            index, segments, raw = future.result()
                            key = f"clio-derived/{run['id']}/{run['token']}/chunk-{index}.json"
                            put(key, json.dumps({"segments": segments, "raw": raw}).encode(), "application/json")
                            completed[index] = {"index": index, "key": key}
                            p["chunks"] = sorted(completed.values(), key=lambda c: c["index"])
                            save("Transcribing")
                        except Exception as exc:
                            errors.append(exc)
                if errors:
                    raise max(errors, key=lambda e: getattr(e, "retry_after", 0))
            save("Assembling")
            segments = []
            words = []
            requests = []
            for chunk in p["chunks"]:
                body = s3.get_object(Bucket=bucket, Key=chunk["key"])["Body"]
                try:
                    saved = json.loads(body.read())
                    segments.extend(saved["segments"])
                    raw = saved.get("raw", {})
                    offset, duration = timings[chunk["index"]]
                    for word in raw.get("words", []):
                        normalized = normalize({"segments": [{**word, "text": word["word"]}]}, offset, duration, chunk["index"])[0]
                        word_text = normalized.pop("text")
                        words.append({**normalized, "word": word_text})
                    requests.append({"chunk": chunk["index"], "generation_id": raw.get("generation_id"), "usage": raw.get("usage")})
                finally:
                    body.close()
            document = {"submission_id": run["submission_id"], "file_id": run["file_id"], "run_id": run["id"], "source": source, "pipeline": run["pipeline"], "provider": adapter.name, "model": adapter.model, "speaker_scope": "chunk", "segments": segments}
            text = "\n".join(f"[{s['start']:.1f}s] {s['speaker'] or 'Speaker unknown'}: {s['text']}" for s in segments)
            document.update(words=words, requests=requests, configuration=configuration)
            artifacts = {ext: f"clio-derived/{run['id']}/{run['token']}/transcript.{ext}" for ext in ("json", "txt")}
            put(artifacts["json"], json.dumps(document).encode(), "application/json")
            put(artifacts["txt"], text.encode(), "text/plain; charset=utf-8")
            p["artifacts"] = artifacts
            p.pop("error", None)
            save("Complete", status="Ready", lease_until=None)
    except Exception as exc:
        provider_failure = isinstance(exc, PermanentProviderError)
        permanent = provider_failure or isinstance(exc, (PermanentMediaError, subprocess.CalledProcessError))
        importing = source is None or not source.get("key")
        p["error"] = str(exc) if provider_failure else "The media could not be decoded or has no audio." if permanent else "Fathom recording import could not finish. An operator can retry if it fails." if importing else "Transcription could not finish. Completed chunks have been preserved."
        terminal = permanent or run["attempts"] >= 3
        delay = max(30 * 2 ** min(run["attempts"] - 1, 6) + random.uniform(0, 10), getattr(exc, "retry_after", 0))
        try:
            save("Failed" if terminal else "Waiting", status="Failed" if terminal else "RetryScheduled", available_at=uploads.now() + timedelta(seconds=delay), lease_until=None)
        except Exception:
            log.warning("Run checkpoint unavailable; lease recovery will resume work")
        log.warning("Recording job failed: run=%s category=%s", run["id"], type(exc).__name__)
    finally:
        stop.set()
        thread.join(timeout=2)


def main():
    settings = uploads.get_settings()
    if not settings.transcription_enabled or not settings.transcription_adapter:
        raise SystemExit("Enable transcription and configure the adapter before starting the worker.")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise SystemExit("Install ffmpeg and ffprobe or use Docker Compose.")
    adapter = importlib.import_module(settings.transcription_adapter).create_adapter()
    adapter.validate_configuration()
    from app.celery_app import celery_app
    celery_app.worker_main(["worker", "--loglevel=INFO", "--concurrency=1"])


if __name__ == "__main__":
    main()
