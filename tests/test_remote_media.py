import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.remote_media import ExpiredMediaURL, download
from app.transcription_errors import PermanentProviderError, RetryableProviderError


class RemoteMediaTests(unittest.TestCase):
    def test_public_https_download_pins_destination_and_sends_no_credentials(self):
        response = Mock(status=200)
        response.getheader.side_effect = lambda name, default=None: {"Content-Length": "8"}.get(name, default)
        response.read.side_effect = [b"original", b""]
        with tempfile.TemporaryDirectory() as directory, \
             patch("app.remote_media.resolve_addresses", return_value={"8.8.8.8"}), \
             patch("app.remote_media.http.client.HTTPSConnection") as factory, \
             patch("app.remote_media.socket.create_connection") as connect:
            connection = factory.return_value
            connection.getresponse.return_value = response
            target = Path(directory) / "recording"
            download("https://media.example/recording?signature=private", target, 8, 30)
            self.assertEqual(target.read_bytes(), b"original")
            connection.request.assert_called_once_with("GET", "/recording?signature=private", headers={"Accept-Encoding": "identity"})
            connection._create_connection(("ignored.example", 443), 30, None)
            connect.assert_called_once_with(("8.8.8.8", 443), 30, None)
            self.assertEqual(factory.call_args.args[0], "media.example")
            self.assertIsNotNone(factory.call_args.kwargs["context"])
            connection.close.assert_called_once()

    def test_private_mixed_addresses_and_unsafe_urls_never_connect(self):
        with patch("app.remote_media.http.client.HTTPSConnection") as factory:
            for url in ("http://media.example/file", "https://user:pass@media.example/file", "https://media.example:444/file", "https://media.example/file#fragment"):
                with self.subTest(url=url), self.assertRaises(PermanentProviderError):
                    download(url, Path("unused"), 8, 30)
            for addresses in ({"127.0.0.1"}, {"169.254.169.254"}, {"8.8.8.8", "10.0.0.1"}):
                with patch("app.remote_media.resolve_addresses", return_value=addresses), self.assertRaises(PermanentProviderError):
                    download("https://media.example/file", Path("unused"), 8, 30)
            factory.assert_not_called()

    def test_redirect_expiry_and_truncated_or_oversized_streams(self):
        cases = [(302, None, [], RetryableProviderError), (403, None, [], ExpiredMediaURL),
                 (200, "9", [], RetryableProviderError), (200, None, [b"short", b""], RetryableProviderError),
                 (200, None, [b"too large"], PermanentProviderError)]
        for status, length, chunks, error in cases:
            with self.subTest(status=status, length=length, chunks=chunks), tempfile.TemporaryDirectory() as directory, \
                 patch("app.remote_media.resolve_addresses", return_value={"8.8.8.8"}), \
                 patch("app.remote_media.http.client.HTTPSConnection") as factory:
                response = factory.return_value.getresponse.return_value
                response.status = status
                response.getheader.side_effect = lambda name, default=None: length if name == "Content-Length" else default
                response.read.side_effect = chunks
                with self.assertRaises(error):
                    download("https://media.example/file", Path(directory) / "recording", 8, 30)
                factory.return_value.close.assert_called_once()
