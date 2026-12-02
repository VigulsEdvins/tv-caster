"""A kinogo cast whose cached cinemar link expired re-reads the page for a fresh link instead of failing."""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server

PAGE = "https://kinogo2026.com/26547-golodnye-igry-i-vspyhnet-plamja.html"


def test_expired_cinemar_link_is_refreshed():
    server._kinogo_url_cache[PAGE] = "https://cinemar.cc/embed/1/+dead"
    server._kinogo_title_cache[PAGE] = "Голодные игры: И вспыхнет пламя (2013)"
    started = []

    def fake_extract(url, **kw):
        if url.endswith("dead"):
            raise Exception("Kinogo extraction failed: Could not find Cinemar data")
        return {"title": "Kinogo Media (Дубляж)", "stream_url": "https://cdn.example/master.m3u8"}

    fake_resolve = lambda u: server._kinogo_url_cache.get(u, "https://cinemar.cc/embed/1/+fresh")
    with mock.patch.object(server.links, "extract_kinogo", fake_extract), \
         mock.patch.object(server.links, "resolve_kinogo_url", fake_resolve), \
         mock.patch.object(server.casting, "resolve_kinogo_url", fake_resolve), \
         mock.patch.object(server.casting, "start_direct_stream", lambda *a, **k: started.append(a)), \
         mock.patch.object(server.casting, "tv_stop", lambda: None), \
         mock.patch.object(server.casting, "adb_launch_tv_player", lambda: None), \
         mock.patch.object(server.casting, "ensure_media_info_cached", lambda u: None), \
         mock.patch.object(server.casting, "add_history", lambda *a, **k: None), \
         mock.patch.object(server.casting, "fetch_thumb", lambda u: None):
        server.handle_cast_request(PAGE)
    assert PAGE not in server._kinogo_url_cache
    assert started and started[0][2] == "https://cdn.example/master.m3u8"
    assert started[0][1] == "Голодные игры: И вспыхнет пламя (2013) (Дубляж)"  # cinemar has no title: the page's is used
    assert server.app_state["url"] == PAGE  # resume position is saved under the page, not the expiring cinemar link


def test_expired_direct_link_recasts_once_from_tv_position():
    calls = []
    old = server.state.current_session_id
    sid = int((server.time.time() - 3600) * 1000)  # cast an hour ago, then paused
    server.active_sessions[sid] = {"recast": lambda: calls.append(1)}
    server.state.current_session_id = sid
    try:
        server.recast_if_expired(sid)
        server.recast_if_expired(sid)  # the TV retries: still one re-cast
        assert calls == [1]
        fresh = int(server.time.time() * 1000)  # link dead right away: no re-cast loop
        server.active_sessions[fresh] = {"recast": lambda: calls.append(2)}
        server.state.current_session_id = fresh
        server.recast_if_expired(fresh)
        assert calls == [1]
    finally:
        server.state.current_session_id = old
        server.active_sessions.pop(sid, None)
        server.active_sessions.pop(fresh, None)


def test_resume_after_long_pause_recasts_right_away():
    import json, threading, urllib.request
    httpd = server.ThreadedServer(("127.0.0.1", 0), server.TVCasterHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def report(state):
        req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/api/tv/report",
                                     data=json.dumps({"state": state, "position": 100}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()

    sid = 123
    calls = []
    old = server.state.current_session_id
    server.state.current_session_id = sid
    server.active_sessions[sid] = {"direct_stream": True}
    try:
        with mock.patch.object(server.http_handler, "recast_if_expired", calls.append), \
             mock.patch.dict(server.app_state, {"url": None}):  # keep the real history.json untouched
            report("PLAYING")
            report("PAUSED_PLAYBACK")
            report("PLAYING")  # short pause: nothing
            assert calls == []
            report("PAUSED_PLAYBACK")
            server.tv_player_state["paused_at"] -= server.LONG_PAUSE_RECAST + 1
            report("PAUSED_PLAYBACK")  # periodic reports while paused keep the pause start
            report("PLAYING")
            assert calls == [sid]
    finally:
        httpd.shutdown(); httpd.server_close()
        server.state.current_session_id = old
        server.active_sessions.pop(sid, None)


def test_tv_gets_the_kinogo_page_not_the_cinemar_link():
    """The TV sends serverState.url back (favorites, episode picks): it must be the page, the cinemar link expires."""
    server.toggle_favorite(PAGE, "Голодные игры")
    with mock.patch.dict(server.app_state, {"url": PAGE, "episode": None}), \
         mock.patch.object(server.casting, "normalize_url", lambda u: "https://cinemar.cc/embed/1/+token"), \
         mock.patch.object(server.casting, "neighbor_episode", lambda *a: None):
        payload = server.build_tv_state_payload()
    assert payload["url"] == PAGE
    assert payload["is_favorite"]
