"""Fake booking server for rehearsals: rejects bookings before RELEASE, first one after wins.
Usage: python tests/mock_server.py <release_epoch_seconds> [port]"""
import json, sys, threading, time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RELEASE = float(sys.argv[1]); PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8765
lock, taken = threading.Lock(), set()

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def reply(self, code, obj, head=False):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Date", formatdate(time.time(), usegmt=True))
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        if not head: self.wfile.write(b)
    def do_HEAD(self): self.reply(200, {}, head=True)
    def do_GET(self): self.reply(200, {"ok": True})
    def do_POST(self):
        now = time.time(); body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/auth/login": return self.reply(200, {"access_token": "tok123"})
        key = (body["courtId"], body["startTime"])
        with lock:
            if now < RELEASE: return self.reply(409, {"error": "not released", "early_ms": round((RELEASE-now)*1e3, 1)})
            if key in taken: return self.reply(409, {"error": "taken"})
            taken.add(key)
        self.reply(201, {"bookingId": "B1", "late_ms": round((now-RELEASE)*1e3, 1)})

ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
