"""Stop must really stop: the TV player re-attaches to any stream_url it still sees in the state."""
import json
import os
import sys
import threading
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server


def test_stop_clears_the_stream_the_tv_would_reattach_to():
    httpd = server.ThreadedServer(("127.0.0.1", 0), server.TVCasterHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        for path, body in (("/api/tv/action", {"action": "stop"}), ("/api/control", {"action": "stop"})):
            server.tv_player_state["stream_url"] = "http://x/direct/hls.m3u8?v=1"
            req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}{path}", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=5).read()
            assert not server.build_tv_state_payload()["stream_url"], path
    finally:
        httpd.shutdown()
        httpd.server_close()
