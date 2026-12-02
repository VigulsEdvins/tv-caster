import json
import os
import sys
import threading
import time
import unittest
from unittest import mock
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server


class TestPendingSeek(unittest.TestCase):
    """A seek sent while the TV is still loading a direct stream is repeated once the TV plays."""

    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadedServer(("127.0.0.1", 0), server.TVCasterHandler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _post(self, path, payload):
        req = urllib.request.Request(self.base + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode())

    def setUp(self):
        self.sid = server.state.current_session_id = 424242
        server.active_sessions[self.sid] = {"direct_stream": True, "cancel_event": threading.Event()}
        server.tv_player_state.update(last_load_ts=time.time(), duration=0.0, state="PLAYING", position=0.0)
        server.tv_player_state.pop("pending_seek", None)
        self.seeks = []
        self._orig = server.tv_seek
        server.http_handler.tv_seek = lambda t: self.seeks.append(float(t))

    def tearDown(self):
        server.http_handler.tv_seek = self._orig
        server.active_sessions.pop(self.sid, None)
        server.tv_player_state.pop("pending_seek", None)

    def _settle(self):
        server.tv_player_state["pending_seek"]["at_target_since"] -= server.http_handler.PENDING_SEEK_SETTLE + 1

    def test_seek_while_loading_is_repeated(self):
        self._post("/api/tv/action", {"action": "seek", "target": 3000})
        self.assertEqual(self.seeks, [3000.0])
        self.assertEqual(server.tv_player_state["pending_seek"]["target"], 3000)
        self._post("/api/tv/report", {"state": "PLAYING", "position": 2.0})  # duration unknown: still loading
        self.assertEqual(self.seeks, [3000.0])
        self._post("/api/tv/report", {"state": "PLAYING", "position": 2.0, "duration": 7200})
        self.assertEqual(self.seeks, [3000.0, 3000.0])
        self._post("/api/tv/report", {"state": "PLAYING", "position": 3001.0, "duration": 7200})
        self._settle()
        self._post("/api/tv/report", {"state": "PLAYING", "position": 3004.0, "duration": 7200})
        self.assertEqual(self.seeks, [3000.0, 3000.0])
        self.assertNotIn("pending_seek", server.tv_player_state)

    def test_no_repeat_when_already_there(self):
        self._post("/api/tv/action", {"action": "seek", "target": 3000})
        self._post("/api/tv/report", {"state": "PLAYING", "position": 3001.0, "duration": 7200})
        self.assertIn("pending_seek", server.tv_player_state)  # the loading player may still jump back
        self._settle()
        self._post("/api/tv/report", {"state": "PLAYING", "position": 3004.0, "duration": 7200})
        self.assertEqual(self.seeks, [3000.0])
        self.assertNotIn("pending_seek", server.tv_player_state)

    def test_jump_back_to_cast_start_after_load_is_seeked_again(self):
        """ExoPlayer reports the seek target while loading, then starts at the cast's start_at."""
        self._post("/api/tv/action", {"action": "seek", "target": 2700})
        self._post("/api/tv/report", {"state": "PLAYING", "position": 2700.0, "duration": 3393})
        self._post("/api/tv/report", {"state": "PLAYING", "position": 2532.0, "duration": 3393})
        self.assertEqual(self.seeks, [2700.0, 2700.0])

    def test_fast_playback_near_target_is_not_seeked_back(self):
        self._post("/api/tv/action", {"action": "seek", "target": 3000})
        server.tv_player_state["pending_seek"]["ts"] -= 4  # 4 s at 2x
        self._post("/api/tv/report", {"state": "PLAYING", "position": 3008.0, "duration": 7200})
        self.assertEqual(self.seeks, [3000.0])

    def test_gives_up_after_three_retries(self):
        self._post("/api/tv/action", {"action": "seek", "target": 3000})
        for _ in range(5):
            self._post("/api/tv/report", {"state": "PLAYING", "position": 10.0, "duration": 7200})
        self.assertEqual(self.seeks, [3000.0] * 4)
        self.assertNotIn("pending_seek", server.tv_player_state)

    def test_cast_start_keeps_a_seek_for_the_same_cast(self):
        self._post("/api/tv/action", {"action": "seek", "target": 3000})
        with mock.patch.object(server.tv, "_issue_tv_command"):
            server.tv_cast_url("http://x/direct/hls.m3u8", "t")
        self.assertEqual(server.tv_player_state["pending_seek"]["target"], 3000)

    def test_seek_of_loaded_player_is_not_pending(self):
        server.tv_player_state.update(last_load_ts=time.time() - 120, duration=7200.0)
        self._post("/api/tv/action", {"action": "seek", "target": 600})
        self.assertNotIn("pending_seek", server.tv_player_state)

    def test_pending_dropped_for_other_session(self):
        self._post("/api/tv/action", {"action": "seek", "target": 3000})
        server.state.current_session_id = 999
        self._post("/api/tv/report", {"state": "PLAYING", "position": 1.0, "duration": 7200})
        self.assertEqual(self.seeks, [3000.0])
        self.assertNotIn("pending_seek", server.tv_player_state)


if __name__ == "__main__":
    unittest.main()
