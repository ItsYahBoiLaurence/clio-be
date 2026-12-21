"""Local signed webhook receiver: python scripts/webhook_receiver.py --bind 0.0.0.0."""
import argparse
import base64
import hashlib
import hmac
import json
import os
import time
from http.server import BaseHTTPRequestHandler, HTTPServer


def verify(secret, headers, body):
    stamp = headers["webhook-timestamp"]
    if abs(time.time() - int(stamp)) > 300:
        raise ValueError("Expired signature")
    key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    message = (headers["webhook-id"] + "." + stamp + ".").encode() + body
    expected = "v1," + base64.b64encode(hmac.digest(key, message, hashlib.sha256)).decode()
    if not any(hmac.compare_digest(part, expected) for part in headers["webhook-signature"].split()):
        raise ValueError("Invalid signature")
    event = json.loads(body)
    if event["event_id"] != headers["webhook-id"] or event["event_type"] != "clio.transcript.ready.v1":
        raise ValueError("Invalid event")
    return event


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()
    secret = os.environ.get("WEBHOOK_RECEIVER_SECRET")
    if not secret:
        parser.error("Set WEBHOOK_RECEIVER_SECRET to the subscription signing secret")

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            self.connection.settimeout(10)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1048576:
                    raise ValueError("Invalid body length")
                event = verify(secret, self.headers, self.rfile.read(length))
            except (ValueError, KeyError, TypeError, OSError):
                self.send_response(400)
                self.end_headers()
                return
            print(json.dumps(event, ensure_ascii=False), flush=True)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer((args.bind, args.port), Receiver) as server:
        print(f"Listening on {args.bind}:{args.port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
