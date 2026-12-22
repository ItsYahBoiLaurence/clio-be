"""Bounded recording downloads, pinned to a validated public HTTPS destination."""
import http.client
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from app.transcription_errors import PermanentProviderError, RetryableProviderError
from app.webhooks import public_address, resolve_addresses


class ExpiredMediaURL(RetryableProviderError):
    pass


def download(url, target, expected_size, timeout):
    # Only URLs returned by Fathom's authenticated download API reach this function.
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.password is not None or parsed.fragment
                or len(url) > 16384 or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
            raise ValueError
        addresses = resolve_addresses(parsed.hostname)
        if not addresses or any(not public_address(address) for address in addresses):
            raise ValueError
    except ValueError:
        raise PermanentProviderError("Fathom returned an unsafe recording download URL.") from None

    connection = http.client.HTTPSConnection(parsed.hostname, timeout=30, context=ssl.create_default_context())
    # Retain the original hostname for TLS/SNI, without a second DNS lookup.
    address = sorted(addresses)[0]
    connection._create_connection = lambda dest, wait, source_address: socket.create_connection((address, 443), wait, source_address)

    def expire():
        if connection.sock:
            try:
                connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        connection.close()

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    deadline = time.monotonic() + timeout
    timer.start()
    try:
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        connection.request("GET", path, headers={"Accept-Encoding": "identity"})
        response = connection.getresponse()
        if response.status in {401, 403, 404, 410}:
            raise ExpiredMediaURL()
        if response.status != 200:
            # Redirects are deliberately not followed; never forward API credentials.
            raise RetryableProviderError()
        if response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise PermanentProviderError("Fathom returned an unsupported recording encoding.")
        length = response.getheader("Content-Length")
        if length is not None and (not length.isdigit() or int(length) != expected_size):
            raise RetryableProviderError()
        received = 0
        with target.open("wb") as output:
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Recording download timed out")
                chunk = response.read(min(1024 * 1024, expected_size - received + 1))
                if not chunk:
                    break
                received += len(chunk)
                if received > expected_size:
                    raise PermanentProviderError("Fathom recording exceeded its declared size.")
                output.write(chunk)
        if received != expected_size:
            raise RetryableProviderError()
    finally:
        timer.cancel()
        connection.close()
