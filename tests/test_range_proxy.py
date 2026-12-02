"""_start_range_proxy reads upstream in Range chunks (googlevideo throttles one long request) and answers Range itself."""
import http.server
import os
import re
import socketserver
import sys
import threading
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server

DATA = bytes(range(256)) * 4000  # ~1 MB


def _upstream(asked):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            a, b = map(int, re.match(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups())
            b = min(b, len(DATA) - 1)
            asked.append((a, b))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(DATA)}")
            self.send_header("Content-Length", str(b - a + 1))
            self.end_headers()
            self.wfile.write(DATA[a:b + 1])

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_chunked_whole_and_ranged(monkeypatch):
    monkeypatch.setattr(server.streaming, "_PROXY_CHUNK", 300_000)
    asked = []
    up = _upstream(asked)
    fed = []
    proxy, url = server._start_range_proxy(f"http://127.0.0.1:{up.server_address[1]}/v", threading.Event(), fed.append)
    try:
        assert urllib.request.urlopen(url).read() == DATA
        assert len(asked) == 4 and all(b - a < 300_000 for a, b in asked)  # 4 short requests, not one long
        assert sum(fed) == len(DATA)
        r = urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=500000-"}))
        assert r.status == 206 and r.headers["Content-Range"] == f"bytes 500000-{len(DATA) - 1}/{len(DATA)}"
        assert r.read() == DATA[500000:]
    finally:
        proxy.shutdown()
        up.shutdown()
