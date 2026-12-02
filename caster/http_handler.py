"""The HTTP server: web UI, TV page, JSON API, stream/proxy endpoints."""
import html
import http.cookiejar
import http.server
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import shutil
from extractors.tools import YT_DLP_BIN, NODE_BIN
from extractors.net import curl_fetch, curl_fetch_bytes, resolve_redirects, DL_HEADERS
from extractors.lsm import _lsm_sessions, generate_lsm_master_playlist
from extractors.net import urlopen_fast
from caster import state
from caster.state import BASE_DIR, CACHE_DIR, CURRENT_FILE, _direct_sessions, _inspect_cache, _issue_tv_command, _notify_tv_listeners, _tv_event_cond, active_sessions, app_state, cancel_session, friendly_error, get_ffmpeg, hms_to_sec, save_settings, session_lock, settings, tv_player_state
from caster.local_media import browse_local_dir, find_local_video_by_name, resolve_local_path
from caster.history import build_tv_favorites_payload, build_tv_history_payload, delete_history, is_favorite, load_history, load_queue, queue_add, queue_clear, queue_move, queue_remove, toggle_favorite, update_history
from caster.tv import TV, list_tvs, refresh_tv, select_tv, tv_get_position, tv_get_volume, tv_pause, tv_play, tv_seek, tv_set_volume, tv_stop
from caster.links import inspect_url, neighbor_episode, normalize_url, search_titles
from caster.casting import LONG_PAUSE_RECAST, _b64_decode_url, build_tv_state_payload, cast_neighbor, cast_queue_item, handle_cast_request, recast_if_expired, rewrite_hls_playlist, switch_audio

MANIFEST = {
    "name": "TV Caster Hub",
    "short_name": "TV Caster",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0b1120",
    "theme_color": "#0b1120",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
}
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#38bdf8"/><stop offset="1" stop-color="#818cf8"/></linearGradient></defs><rect width="512" height="512" rx="112" fill="#0b1120"/><rect x="96" y="132" width="320" height="200" rx="28" fill="none" stroke="url(#g)" stroke-width="28"/><path d="M226 190l76 42-76 42z" fill="url(#g)"/><path d="M160 396h192" stroke="url(#g)" stroke-width="28" stroke-linecap="round"/></svg>"""
TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "index.html")
TV_TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "tv_player.html")
STATIC_DIR = os.path.join(BASE_DIR, "static")

PENDING_SEEK_SETTLE = 3  # seconds at the target before a seek sent while loading counts as done


class TVCasterHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        p = self.path or ""
        if "/api/status" in p or "/api/tv/state" in p or "/api/tv/report" in p:
            return  # polled every second, would flood the log
        super().log_message(fmt, *args)

    def do_HEAD(self):
        if self.path.startswith("/stream.ts"):
            self.serve_stream(send_body=False)
        elif self.path.startswith("/direct/stream"):
            self.serve_direct_stream(send_body=False)
        elif self.path.startswith("/local/stream"):
            self.serve_local_stream(send_body=False)
        elif self.path.startswith("/api/thumb/"):
            self.serve_thumb(send_body=False)
        elif self.path.startswith("/direct/hls.m3u8") or self.path.startswith("/lsm/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
        elif self.path.startswith("/direct/dash.mpd"):
            self.send_response(200)
            self.send_header("Content-Type", "application/dash+xml")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        clean = self.path.split("?")[0]
        if clean in ("/", "/index.html"):
            self.serve_ui()
        elif clean in ("/tv", "/tv/"):
            self.serve_tv_ui()
        elif clean == "/api/tv/state":
            self.send_json(build_tv_state_payload())
        elif clean == "/api/tv/events":
            self.serve_tv_events()
        elif clean in ("/player.apk", "/tv.apk", "/static/tv-caster-player.apk"):
            self.serve_static("/static/tv-caster-player.apk")
        elif clean.startswith("/static/"):
            self.serve_static(clean)
        elif clean == "/api/status":
            self.serve_status()
        elif clean == "/api/history":
            self.serve_history()
        elif clean == "/api/tv/history":
            self.send_json({"ok": True, "items": build_tv_history_payload()})
        elif clean == "/api/favorites":
            self.send_json({"ok": True, "items": build_tv_favorites_payload()})
        elif clean == "/api/queue":
            self.send_json({"ok": True, "items": load_queue()})
        elif clean == "/api/tvs":
            devices = list_tvs()
            self.send_json({"current": TV["ip"], "devices": [{"ip": d["ip"], "name": d["name"]} for d in devices]})
        elif clean == "/api/search":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("q", [""])[0]
            try:
                self.send_json({"ok": True, "results": search_titles(q)})
            except Exception as e:
                self.send_json({"ok": False, "error": "Поиск недоступен: " + friendly_error(e)[0], "results": []})
        elif clean == "/api/settings":
            self.send_json(settings)
        elif clean == "/manifest.webmanifest":
            self.send_bytes(json.dumps(MANIFEST).encode(), "application/manifest+json")
        elif clean == "/icon.svg":
            self.send_bytes(ICON_SVG.encode(), "image/svg+xml")
        elif clean.startswith("/stream.ts"):
            self.serve_stream(send_body=True)
        elif clean.startswith("/stream.mp4"):
            self.serve_stream_mp4()
        elif clean.startswith("/local/stream"):
            self.serve_local_stream(send_body=True)
        elif clean.startswith("/api/thumb/"):
            self.serve_thumb()
        elif clean == "/api/local/browse":
            self.serve_local_browse()
        elif clean == "/api/local/find":
            self.serve_local_find()
        elif clean == "/direct/hls.m3u8":
            self.serve_direct_hls()
        elif clean == "/direct/dash.mpd":
            self.serve_direct_dash()
        elif clean == "/direct/stream":
            self.serve_direct_stream(send_body=True)
        elif clean == "/lsm/master.m3u8":
            self.serve_lsm_playlist()
        else:
            self.send_error(404)

    def do_POST(self):
        clean = self.path.split("?")[0]
        content_len = int(self.headers.get("Content-Length", 0))
        post_body = self.rfile.read(content_len).decode("utf-8")
        try:
            data = json.loads(post_body)
        except Exception:
            data = {}

        if clean == "/api/inspect":
            url = data.get("url", "")
            if not url:
                self.send_json({"ok": False, "error": "URL required"})
                return
            try:
                info = inspect_url(url)
                self.send_json(info)
            except Exception as e:
                self.send_json({"ok": False, "error": friendly_error(e)[0]})

        elif clean == "/api/tv/report":
            prev_state = tv_player_state.get("state")
            if "state" in data and data["state"]:
                tv_player_state["state"] = str(data["state"])
            if "position" in data and data["position"] is not None:
                tv_player_state["position"] = max(0.0, float(data["position"]))
            now_state = tv_player_state.get("state")
            if now_state == "PAUSED_PLAYBACK" and prev_state != now_state:
                tv_player_state["paused_at"] = time.time()
            elif now_state == "PLAYING" and prev_state == "PAUSED_PLAYBACK":
                # resumed after a long pause: the direct link's token is likely dead, get a fresh one right away
                if time.time() - tv_player_state.pop("paused_at", time.time()) > LONG_PAUSE_RECAST:
                    if (active_sessions.get(state.current_session_id) or {}).get("direct_stream") and \
                            not (_direct_sessions.get(state.current_session_id) or {}).get("local_file"):
                        recast_if_expired(state.current_session_id)
            if "duration" in data and data["duration"] is not None and 0 < float(data["duration"]) < 43200:
                tv_player_state["duration"] = max(0.0, float(data["duration"]))
            if "volume" in data and data["volume"] is not None:
                tv_player_state["volume"] = max(0, min(100, int(data["volume"])))
            tv_player_state["last_report_at"] = time.time()
            ps = tv_player_state.get("pending_seek")
            if ps:
                if ps["sid"] != state.current_session_id or time.time() - ps["ts"] > 90:
                    tv_player_state.pop("pending_seek", None)
                elif tv_player_state["state"] == "PLAYING" and float(tv_player_state.get("duration") or 0) > 0:
                    # a loading player reports the seek target as its position, then jumps back to the cast's start:
                    # done only once the position has stayed at the target for a few seconds
                    now = time.time()
                    ahead = float(tv_player_state.get("position") or 0) - ps["target"]
                    if not -5 <= ahead <= 5 + (now - ps.get("sent", ps["ts"])) * 2.5:  # room for playback up to 2x
                        if ps.get("tries", 0) < 3:
                            ps["tries"] = ps.get("tries", 0) + 1
                            ps["at_target_since"] = None
                            ps["sent"] = now
                            tv_seek(ps["target"])
                        else:
                            tv_player_state.pop("pending_seek", None)
                    elif not ps.get("at_target_since"):
                        ps["at_target_since"] = now
                    elif now - ps["at_target_since"] >= PENDING_SEEK_SETTLE:
                        tv_player_state.pop("pending_seek", None)
            rep_url = app_state.get("url")
            rep_ep = app_state.get("episode")
            rep_pos = float(tv_player_state.get("position") or 0)
            rep_dur = float(tv_player_state.get("duration") or 0)
            if rep_url and rep_pos >= 5:
                update_history(
                    rep_url,
                    rep_ep,
                    position=int(rep_pos),
                    duration=int(rep_dur) if rep_dur > 0 else None,
                    completed=bool(rep_dur > 60 and rep_pos >= rep_dur * 0.90),
                )
            self.send_json({"ok": True})

        elif clean == "/api/tv/action":
            action = data.get("action", "")
            opts = app_state.setdefault("opts", {})
            url = app_state.get("url") or ""
            cur_pos = int(tv_player_state.get("position") or 0)
            params = json.dumps({k: v for k, v in data.items() if k != "action"}, ensure_ascii=False)[:200]
            # who switched the episode / seeked: the access log alone only says "POST /api/tv/action"
            print(f"[tv action] {action} {params} from {self.client_address[0]} at {cur_pos}s", flush=True)

            if action == "set_speed":
                spd = data.get("speed", "1.0x")
                opts["speed"] = spd
                info = active_sessions.get(state.current_session_id) or {}
                if not url or info.get("direct_stream"):
                    _issue_tv_command("speed", target=spd)
                    self.send_json({"ok": True, "speed": spd})
                    return
                app_state.update(status="preparing", stage="extract", status_text=f"Меняю скорость: {spd}…", download_progress=0)
                _notify_tv_listeners()
                threading.Thread(
                    target=handle_cast_request,
                    kwargs=dict(
                        url=url,
                        translation_id=opts.get("translation_id"),
                        quality=opts.get("quality", "720p"),
                        speed=spd,
                        start_at=cur_pos,
                        audio_idx=app_state.get("audio_index", 0),
                        episode=app_state.get("episode"),
                        translation_title=opts.get("translation_title"),
                        seamless=True,
                    ),
                    daemon=True,
                ).start()
                self.send_json({"ok": True, "speed": spd})
            elif action == "play":
                tv_play()
                self.send_json({"ok": True})
            elif action == "pause":
                tv_pause()
                self.send_json({"ok": True})
            elif action == "toggle_pause":
                if tv_player_state.get("state") == "PLAYING":
                    tv_pause()
                else:
                    tv_play()
                self.send_json({"ok": True, "state": tv_player_state.get("state")})
            elif action == "seek":
                target_raw = data.get("target", 0)
                target_sec = hms_to_sec(target_raw) if isinstance(target_raw, str) and ":" in target_raw else int(float(target_raw or 0))
                target_sec = max(0, target_sec)
                from_tv = bool(data.get("from_tv"))
                info = active_sessions.get(state.current_session_id) or {}
                spd = opts.get("speed", "1.0x")
                stream_offset = float(info.get("stream_offset") or 0)
                if info.get("direct_stream"):
                    tv_seek(target_sec)
                    # The TV may still be loading and drop the command: repeat it from /api/tv/report once it plays
                    if time.time() - float(tv_player_state.get("last_load_ts") or 0) < 25 or float(tv_player_state.get("duration") or 0) <= 0:
                        tv_player_state["pending_seek"] = {"target": target_sec, "sid": state.current_session_id, "ts": time.time()}
                elif url:
                    app_state.update(status="preparing", stage="extract", status_text="Перематываю…", download_progress=0)
                    _notify_tv_listeners()
                    threading.Thread(
                        target=handle_cast_request,
                        kwargs=dict(
                            url=url,
                            translation_id=opts.get("translation_id"),
                            quality=opts.get("quality", "720p"),
                            speed=spd,
                            start_at=target_sec,
                            audio_idx=app_state.get("audio_index", 0),
                            episode=app_state.get("episode"),
                            translation_title=opts.get("translation_title"),
                            seamless=True,
                        ),
                        daemon=True,
                    ).start()
                else:
                    tv_seek(target_sec)
                self.send_json({"ok": True, "position": float(target_sec)})
            elif action == "volume":
                tv_set_volume(data.get("value", 80))
                self.send_json({"ok": True, "volume": tv_player_state.get("volume")})
            elif action == "stop":
                with session_lock:
                    if state.current_session_id in active_sessions:
                        cancel_session(active_sessions[state.current_session_id])
                tv_stop()
                tv_player_state["stream_url"] = ""  # else the TV sees a live stream in the state and re-attaches to it
                app_state["status"] = "idle"
                app_state["status_text"] = "Остановлено"
                self.send_json({"ok": True})
            elif action in ("next_episode", "prev_episode"):
                ok, err = cast_neighbor(1 if action == "next_episode" else -1)
                self.send_json({"ok": ok, "error": err})
            elif action == "switch_episode":
                ep = data.get("episode")
                if not url or not ep:
                    self.send_json({"ok": False, "error": "URL or episode missing"})
                    return
                start_sec = int(float(data.get("start_at") or 0))
                threading.Thread(
                    target=handle_cast_request,
                    kwargs=dict(
                        url=url,
                        translation_id=opts.get("translation_id"),
                        quality=opts.get("quality", "720p"),
                        speed=opts.get("speed", "1.0x"),
                        start_at=start_sec,
                        audio_idx=app_state.get("audio_index", 0),
                        episode=ep,
                        translation_title=opts.get("translation_title"),
                    ),
                    daemon=True,
                ).start()
                self.send_json({"ok": True, "episode": ep})
            elif action == "switch_translation":
                tr_id = data.get("translation_id")
                tr_title = data.get("translation_title")
                opts["translation_id"] = tr_id
                opts["translation_title"] = tr_title
                if not url:
                    self.send_json({"ok": False, "error": "No active media URL"})
                    return
                threading.Thread(
                    target=handle_cast_request,
                    kwargs=dict(
                        url=url,
                        translation_id=tr_id,
                        quality=opts.get("quality", "720p"),
                        speed=opts.get("speed", "1.0x"),
                        start_at=cur_pos,
                        audio_idx=0,
                        episode=app_state.get("episode"),
                        translation_title=tr_title,
                        seamless=True,
                    ),
                    daemon=True,
                ).start()
                self.send_json({"ok": True, "translation_id": tr_id})
            elif action == "switch_audio_track":
                idx = int(data.get("index", 0))
                ok, err = switch_audio(idx)
                self.send_json({"ok": ok, "error": err})
            elif action == "switch_quality":
                qual = data.get("quality", "720p")
                opts["quality"] = qual
                if not url:
                    self.send_json({"ok": True, "quality": qual})
                    return
                app_state.update(status="preparing", stage="extract", status_text=f"Меняю качество: {qual}…", download_progress=0)
                _notify_tv_listeners()
                threading.Thread(
                    target=handle_cast_request,
                    kwargs=dict(
                        url=url,
                        translation_id=opts.get("translation_id"),
                        quality=qual,
                        speed=opts.get("speed", "1.0x"),
                        start_at=cur_pos,
                        audio_idx=app_state.get("audio_index", 0),
                        episode=app_state.get("episode"),
                        translation_title=opts.get("translation_title"),
                        seamless=True,
                    ),
                    daemon=True,
                ).start()
                self.send_json({"ok": True, "quality": qual})
            elif action == "set_player_mode":
                tv_player_state["use_custom_player"] = bool(data.get("use_custom_player", True))
                self.send_json({"ok": True, "use_custom_player": tv_player_state["use_custom_player"]})
            elif action == "cast_from_tv":
                target_url = data.get("url") or url
                if not target_url:
                    self.send_json({"ok": False, "error": "URL required"})
                    return
                ep = data.get("episode") or None
                start_at = int(float(data.get("start_at") or 0))
                qual = data.get("quality") or opts.get("quality", "720p")
                spd = data.get("speed") or opts.get("speed", "1.0x")
                tr_id = data.get("translation_id") if "translation_id" in data else opts.get("translation_id")
                tr_title = data.get("translation_title") if "translation_title" in data else opts.get("translation_title")
                threading.Thread(
                    target=handle_cast_request,
                    kwargs=dict(
                        url=target_url,
                        translation_id=tr_id,
                        quality=qual,
                        speed=spd,
                        start_at=start_at,
                        audio_idx=int(data.get("audio_index") or 0),
                        episode=ep,
                        translation_title=tr_title,
                    ),
                    daemon=True,
                ).start()
                self.send_json({"ok": True})
            elif action == "toggle_favorite":
                target_url = data.get("url") or url
                if not target_url:
                    self.send_json({"ok": False, "error": "URL required"})
                    return
                is_fav = toggle_favorite(
                    target_url,
                    title=data.get("title") or app_state.get("title"),
                    thumb=data.get("thumb")
                )
                self.send_json({"ok": True, "is_favorite": is_fav})
            else:
                self.send_json({"ok": False, "error": f"Unknown action: {action}"})

        elif clean == "/api/favorites/toggle":
            target_url = data.get("url")
            if not target_url:
                self.send_json({"ok": False, "error": "URL required"})
                return
            is_fav = toggle_favorite(target_url, title=data.get("title"), thumb=data.get("thumb"))
            self.send_json({"ok": True, "is_favorite": is_fav, "items": build_tv_favorites_payload()})

        elif clean == "/api/cast":
            url = data.get("url", "")
            if not url:
                self.send_json({"ok": False, "error": "URL required"})
                return
            args = (url, data.get("translation_id"), data.get("quality", "720p"), data.get("speed", "1.0x"),
                    int(data.get("start_at") or 0), int(data.get("audio_index") or 0),
                    data.get("episode") or None, data.get("translation_title") or None)
            threading.Thread(target=handle_cast_request, args=args, daemon=True).start()
            self.send_json({"ok": True, "message": "Cast initiated"})

        elif clean == "/api/queue":
            action = data.get("action", "add")
            err = ""
            if action == "add":
                items = data.get("items") or [data]
                q = queue_add(items)
            elif action == "remove":
                q = queue_remove(data.get("id"))
            elif action == "move":
                q = queue_move(data.get("id"), int(data.get("delta") or 0))
            elif action == "clear":
                q = queue_clear()
            elif action == "play":
                ok, err = cast_queue_item(data.get("id"))
                q = load_queue()
            else:
                q, err = load_queue(), "Неизвестное действие"
            self.send_json({"ok": not err, "error": err, "items": q})

        elif clean in ("/api/next", "/api/prev"):
            ok, err = cast_neighbor(1 if clean == "/api/next" else -1)
            self.send_json({"ok": ok, "error": err})

        elif clean == "/api/audio_track":
            ok, err = switch_audio(int(data.get("index", 0)))
            self.send_json({"ok": ok, "error": err})

        elif clean == "/api/history/delete":
            delete_history(data.get("url"), data.get("episode"))
            self.send_json({"ok": True})

        elif clean == "/api/history/clear":
            delete_history(None)
            self.send_json({"ok": True})

        elif clean == "/api/tv":
            ip = data.get("ip")
            dev = next((d for d in list_tvs(refresh_tv(prefer_ip=ip)) if d["ip"] == ip), None)
            if dev:
                select_tv(dev)
            self.send_json({"ok": bool(dev), "current": TV["ip"], "name": TV["name"]})

        elif clean == "/api/settings":
            if "autonext" in data:
                settings["autonext"] = bool(data["autonext"])
            if "direct_stream" in data:
                settings["direct_stream"] = bool(data["direct_stream"])
            save_settings()
            self.send_json(settings)

        elif clean == "/api/control":
            action = data.get("action", "")
            if action == "play":
                tv_play()
            elif action == "pause":
                tv_pause()
            elif action == "stop":
                with session_lock:
                    if state.current_session_id in active_sessions:
                        cancel_session(active_sessions[state.current_session_id])
                tv_stop()
                tv_player_state["stream_url"] = ""  # else the TV sees a live stream in the state and re-attaches to it
                app_state["status"] = "idle"
                app_state["status_text"] = "Остановлено"
            elif action == "seek":
                target = data.get("target", "00:00:00")
                tv_seek(target)
            elif action == "volume":
                vol = max(0, min(100, int(data.get("value", 50))))
                tv_set_volume(vol)
            self.send_json({"ok": True})
        else:
            self.send_error(404)

    def send_bytes(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj):
        self.send_bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def serve_status(self):
        tv_pos = tv_get_position()
        vol = tv_get_volume()
        status = app_state["status"]
        info = active_sessions.get(state.current_session_id) or {}
        progress = app_state["download_progress"]
        eta = None
        if status == "downloading" and progress >= 3 and app_state["started_at"]:
            elapsed = time.time() - app_state["started_at"]
            eta = int(elapsed * (100 - progress) / progress)
        cur_u = normalize_url(app_state.get("url") or "")
        opts = app_state.get("opts") or {}
        cached_info = _inspect_cache.get(cur_u) or {}
        cur_thumb = app_state.get("thumb") or cached_info.get("thumb") or ""
        if not cur_thumb and cur_u:
            for h in load_history():
                if h.get("url") == cur_u and h.get("thumb"):
                    cur_thumb = h.get("thumb")
                    break
        status_payload = {
            "app_status": status,
            "stage": app_state["stage"],
            "status_text": app_state["status_text"],
            "title": app_state["title"],
            "url": app_state["url"],
            "thumb": cur_thumb,
            "is_favorite": is_favorite(cur_u) if cur_u else False,
            "playback_speed": opts.get("speed", "1.0x"),
            "quality": opts.get("quality", "720p"),
            "qualities": cached_info.get("qualities", ["1080p", "720p", "480p", "360p"]),
            "speeds": cached_info.get("speeds", ["0.75x", "1.0x", "1.25x", "1.5x", "2.0x"]),
            "translation_title": opts.get("translation_title") or "",
            "is_series": bool(app_state.get("episode") or (re.search(r"(\d+\s*сезон|\d+\s*серия|s\d+e\d+)", app_state.get("title") or "", re.I))),
            "progress": progress,
            "buffered": progress if info.get("active") and status in ("downloading", "playing") else 100,
            "eta": eta,
            "speed": app_state["download_speed"],
            "size": app_state["total_size"],
            "error": app_state["last_error"],
            "error_hint": app_state["error_hint"],
            "tv_state": tv_pos["state"],
            "rel_time": tv_pos["rel_time"],
            "duration": tv_pos["duration"],
            "volume": vol,
            "tv_ip": TV["ip"],
            "tv_name": TV["name"],
            "tv_online": TV["online"],
            "audio_tracks": app_state["audio_tracks"],
            "audio_index": app_state["audio_index"],
            "next_url": bool(load_queue() or (app_state["url"] and neighbor_episode(app_state["url"], app_state.get("episode"), 1))),
            "prev_url": bool(app_state["url"] and neighbor_episode(app_state["url"], app_state.get("episode"), -1)),
            "queue_len": len(load_queue()),
            "seek_pending": (tv_player_state.get("pending_seek") or {}).get("target"),
            "episode": app_state.get("episode"),
            "autonext": settings["autonext"],
        }
        self.send_json(status_payload)

    def serve_history(self):
        self.send_json(load_history())

    def serve_stream(self, send_body=True):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        v_param = query.get("v", [None])[0]
        try:
            req_session_id = int(v_param) if v_param else state.current_session_id
        except Exception:
            req_session_id = state.current_session_id

        session_info = active_sessions.get(req_session_id)
        target_file = session_info["file"] if (session_info and os.path.exists(session_info["file"])) else CURRENT_FILE
        if not session_info and v_param and v_param.isdigit():
            # server restarted mid-playback: a finished file from the old session can still be served
            leftover = os.path.join(CACHE_DIR, f"stream_{v_param}.ts")
            if os.path.exists(leftover):
                target_file = leftover

        if not os.path.exists(target_file):
            self.send_error(404, "Stream file not ready yet")
            return

        is_active = session_info.get("active", False) if session_info else False
        cancel_event = session_info.get("cancel_event") if session_info else threading.Event()
        range_header = self.headers.get("Range")

        if is_active:
            # File is actively growing in background for this session. Continuous live streaming!
            self.send_response(200, "OK")
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Accept-Ranges", "none")
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("Connection", "close")
            self.end_headers()

            if not send_body:
                return

            try:
                with open(target_file, "rb") as f:
                    while not cancel_event.is_set():
                        chunk = f.read(65536)
                        if not chunk:
                            if session_info.get("active", False):
                                time.sleep(0.1)
                                continue
                            else:
                                break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                print("Live stream error:", e)
            return

        # Download is finished! Full file on disk. Support Range requests and seeking.
        file_size = os.path.getsize(target_file)
        start = 0
        end = file_size - 1
        is_range = False

        if range_header:
            m = re.match(r"bytes=(\d+)-(\d*)", range_header)
            if m:
                is_range = True
                start = int(m.group(1))
                if m.group(2):
                    end = int(m.group(2))
                if end >= file_size:
                    end = file_size - 1

        if start > end or start >= file_size:
            self.send_error(416, "Range Not Satisfiable")
            return

        content_length = (end - start) + 1

        if is_range:
            self.send_response(206, "Partial Content")
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        else:
            self.send_response(200, "OK")

        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Content-Length", str(content_length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        if not send_body:
            return

        try:
            with open(target_file, "rb") as f:
                f.seek(start)
                rem = content_length
                while rem > 0 and not cancel_event.is_set():
                    chunk = f.read(min(65536, rem))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    rem -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print("Completed file stream error:", e)

    def serve_ui(self):
        try:
            with open(TEMPLATE_FILE, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(500, "templates/index.html is missing")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def serve_tv_ui(self):
        try:
            with open(TV_TEMPLATE_FILE, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(500, "templates/tv_player.html is missing")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def serve_static(self, clean_path):
        rel = clean_path[len("/static/"):] if clean_path.startswith("/static/") else clean_path.lstrip("/")
        norm_rel = os.path.normpath(rel)
        if norm_rel.startswith(".."):
            self.send_error(403)
            return
        full_path = os.path.join(STATIC_DIR, norm_rel)
        if not os.path.isfile(full_path):
            self.send_error(404)
            return
        ext = os.path.splitext(full_path)[1].lower()
        ctypes = {
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".apk": "application/vnd.android.package-archive",
        }
        ctype = ctypes.get(ext, "application/octet-stream")
        with open(full_path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def serve_tv_events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            while True:
                payload = json.dumps(build_tv_state_payload(), ensure_ascii=False)
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                with _tv_event_cond:
                    _tv_event_cond.wait(timeout=3.5)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def serve_stream_mp4(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        v_param = query.get("v", [None])[0]
        seek_sec = float(query.get("t", ["0"])[0] or 0)
        try:
            req_session_id = int(v_param) if v_param else state.current_session_id
        except Exception:
            req_session_id = state.current_session_id

        session_info = active_sessions.get(req_session_id)
        target_file = session_info["file"] if (session_info and os.path.exists(session_info["file"])) else CURRENT_FILE
        if not session_info and v_param and v_param.isdigit():
            leftover = os.path.join(CACHE_DIR, f"stream_{v_param}.ts")
            if os.path.exists(leftover):
                target_file = leftover

        if not os.path.exists(target_file):
            self.send_error(404, "Stream file not ready yet")
            return

        is_active = session_info.get("active", False) if session_info else False
        cancel_event = session_info.get("cancel_event") if session_info else threading.Event()
        ff = get_ffmpeg()

        self.send_response(200, "OK")
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        proc = None
        try:
            if not is_active and seek_sec > 0:
                cmd = [
                    ff, "-hide_banner", "-loglevel", "error",
                    "-ss", str(seek_sec),
                    "-i", target_file,
                    "-c", "copy", "-bsf:a", "aac_adtstoasc",
                    "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                    "pipe:1"
                ]
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                while not cancel_event.is_set():
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            else:
                cmd = [
                    ff, "-hide_banner", "-loglevel", "error",
                    "-i", "pipe:0",
                    "-c", "copy", "-bsf:a", "aac_adtstoasc",
                    "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                    "pipe:1"
                ]
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

                def feed_ts():
                    try:
                        with open(target_file, "rb") as f:
                            while not cancel_event.is_set() and proc.poll() is None:
                                buf = f.read(65536)
                                if not buf:
                                    if session_info and session_info.get("active", False):
                                        time.sleep(0.1)
                                        continue
                                    break
                                proc.stdin.write(buf)
                    except (BrokenPipeError, OSError, ValueError):
                        pass
                    finally:
                        try:
                            proc.stdin.close()
                        except Exception:
                            pass

                threading.Thread(target=feed_ts, daemon=True).start()
                while not cancel_event.is_set():
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print("MP4 stream error:", e)
        finally:
            if proc and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass

    def serve_lsm_playlist(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        sid_raw = query.get("s", ["0"])[0]
        try:
            sid = int(sid_raw)
        except Exception:
            sid = state.current_session_id
        lsm_data = _lsm_sessions.get(sid) or _lsm_sessions.get(state.current_session_id)
        if not lsm_data:
            self.send_error(404, "LSM stream session not found")
            return
        lang = query.get("lang", [None])[0] or lsm_data.get("chosen_lang")
        qual = query.get("q", [None])[0] or lsm_data.get("quality")
        playlist_content = generate_lsm_master_playlist(lsm_data, chosen_lang=lang, chosen_quality=qual)
        body = playlist_content.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def serve_direct_hls(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        v_raw = query.get("v", [None])[0]
        u_b64 = query.get("u", [None])[0]
        try:
            sid = int(v_raw) if v_raw else state.current_session_id
        except Exception:
            sid = state.current_session_id
        ds = _direct_sessions.get(sid) or _direct_sessions.get(state.current_session_id)
        if ds and ds.get("local_file"):
            return self.serve_local_stream(send_body=True)
        if not ds and not u_b64:
            self.send_error(404, "Direct HLS session not found")
            return
        target_url = _b64_decode_url(u_b64) if u_b64 else ds.get("url", "")
        if not target_url:
            self.send_error(404, "Missing upstream HLS URL")
            return
        req_headers = dict((ds or {}).get("headers") or {"User-Agent": "Mozilla/5.0"})
        final_url = resolve_redirects(target_url, req_headers)
        m3u8_text = curl_fetch(final_url, req_headers, max_time=10)
        if not m3u8_text or not m3u8_text.strip().startswith("#EXTM3U"):
            self.send_error(502, "Upstream HLS playlist invalid or empty")
            recast_if_expired(sid)
            return
        rewritten = rewrite_hls_playlist(m3u8_text, final_url, sid)
        if "#EXTINF:" in m3u8_text:
            try:
                extinfs = [float(x) for x in re.findall(r'#EXTINF:([\d\.]+)', m3u8_text)]
                tot_dur = sum(extinfs)
                if tot_dur > 0:
                    if ds:
                        ds["duration"] = tot_dur
                    if sid == state.current_session_id:
                        tv_player_state["duration"] = tot_dur
            except Exception:
                pass
        body = rewritten.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def serve_direct_dash(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        v_raw = query.get("v", [None])[0]
        u_b64 = query.get("u", [None])[0]
        try:
            sid = int(v_raw) if v_raw else state.current_session_id
        except Exception:
            sid = state.current_session_id
        ds = _direct_sessions.get(sid) or _direct_sessions.get(state.current_session_id)
        if not ds and not u_b64:
            self.send_error(404, "Direct DASH session not found")
            return
        target_url = _b64_decode_url(u_b64) if u_b64 else ds.get("url", "")
        if not target_url:
            self.send_error(404, "Missing upstream DASH URL")
            return
        req_headers = dict((ds or {}).get("headers") or {"User-Agent": "Mozilla/5.0"})
        raw_mpd = curl_fetch(target_url, req_headers, max_time=10)
        if not raw_mpd or "<MPD" not in raw_mpd:
            self.send_error(502, "Upstream DASH manifest invalid or empty")
            return
        base_url = target_url.rsplit("/", 1)[0] + "/"
        if "<BaseURL>" not in raw_mpd:
            m = re.search(r'(<MPD[^>]*>)', raw_mpd)
            if m:
                idx = m.end()
                raw_mpd = raw_mpd[:idx] + f"\n  <BaseURL>{html.escape(base_url)}</BaseURL>" + raw_mpd[idx:]
        body = raw_mpd.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/dash+xml")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def serve_direct_stream(self, send_body=True):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        v_raw = query.get("v", [None])[0]
        u_b64 = query.get("u", [None])[0]
        p_raw = query.get("p", [None])[0]
        try:
            sid = int(v_raw) if v_raw else state.current_session_id
        except Exception:
            sid = state.current_session_id
        ds = _direct_sessions.get(sid) or _direct_sessions.get(state.current_session_id)
        if ds and ds.get("local_file"):
            return self.serve_local_stream(send_body=True)
        if not ds and not u_b64:
            self.send_error(404, "Direct stream session not found")
            return
        target_url = _b64_decode_url(u_b64) if u_b64 else ds.get("url", "")
        if not target_url:
            self.send_error(404, "Missing upstream stream URL")
            return
        hdrs = dict(DL_HEADERS)
        if ds and ds.get("headers"):
            hdrs.update(ds["headers"])
        if "Range" in self.headers:
            hdrs["Range"] = self.headers["Range"]
        session_info = active_sessions.get(sid)
        cancel_event = session_info.get("cancel_event") if (session_info and not p_raw) else threading.Event()
        try:
            req = urllib.request.Request(target_url, headers=hdrs)
            with urlopen_fast(req, connect_timeout=5, read_timeout=20) as r:
                self.send_response(r.status)
                ctype = r.headers.get("Content-Type") or ("video/mp2t" if ".ts" in target_url else "video/mp4")
                self.send_header("Content-Type", ctype)
                self.send_header("Access-Control-Allow-Origin", "*")
                for k in ("Content-Length", "Content-Range", "Accept-Ranges"):
                    if r.headers.get(k):
                        self.send_header(k, r.headers.get(k))
                if not r.headers.get("Accept-Ranges"):
                    self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if not send_body:
                    return
                while not cancel_event.is_set():
                    buf = r.read(256 * 1024)
                    if not buf:
                        break
                    self.wfile.write(buf)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except urllib.error.HTTPError as he:
            try:
                self.send_error(he.code, str(he.reason))
            except Exception:
                pass
            if he.code in (401, 403, 404, 410):
                recast_if_expired(sid)
        except Exception:
            # Fallback to curl_fetch_bytes for TS segments if urllib fails on custom TLS/DNS
            if send_body and (".ts" in target_url or u_b64):
                data = curl_fetch_bytes(target_url, hdrs, max_time=20)
                if data:
                    try:
                        self.send_response(200)
                        self.send_header("Content-Type", "video/mp2t")
                        self.send_header("Access-Control-Allow-Origin", "*")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    except Exception:
                        pass
            try:
                self.send_error(502, "Direct upstream error")
            except Exception:
                pass

    def serve_thumb(self, send_body=True):
        clean = self.path.split("?")[0]
        name = os.path.basename(clean)
        path = os.path.join(CACHE_DIR, name)
        if not os.path.isfile(path):
            self.send_error(404)
            return
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        if not send_body:
            return
        with open(path, "rb") as f:
            self.wfile.write(f.read())

    def serve_local_browse(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        dir_path = query.get("path", [None])[0]
        data = browse_local_dir(dir_path)
        self.send_json(data)

    def serve_local_find(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        filename = query.get("name", [""])[0]
        found = find_local_video_by_name(filename)
        self.send_json({"ok": bool(found), "path": found or ""})

    def serve_local_stream(self, send_body=True):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        v_raw = query.get("v", [None])[0]
        p_raw = query.get("p", [None])[0]
        try:
            sid = int(v_raw) if v_raw else state.current_session_id
        except Exception:
            sid = state.current_session_id

        local_path = None
        if p_raw:
            local_path = resolve_local_path(p_raw)
        if not local_path:
            ds = _direct_sessions.get(sid) or _direct_sessions.get(state.current_session_id) or {}
            local_path = ds.get("local_file")
        if not local_path:
            sinfo = active_sessions.get(sid) or active_sessions.get(state.current_session_id) or {}
            local_path = sinfo.get("local_file")

        if not local_path or not os.path.isfile(local_path):
            self.send_error(404, "Local video file not found")
            return

        file_size = os.path.getsize(local_path)
        ext = os.path.splitext(local_path)[1].lower()
        mime_map = {
            ".mp4": "video/mp4",
            ".m4v": "video/mp4",
            ".mkv": "video/x-matroska",
            ".webm": "video/webm",
            ".ts": "video/mp2t",
            ".mov": "video/quicktime",
            ".avi": "video/x-msvideo",
        }
        ctype = mime_map.get(ext, "video/mp4")

        range_header = self.headers.get("Range")
        start = 0
        end = file_size - 1
        is_range = False

        if range_header:
            m = re.match(r"bytes=(\d+)-(\d*)", range_header)
            if m:
                is_range = True
                start = int(m.group(1))
                if m.group(2):
                    end = int(m.group(2))
                if end >= file_size:
                    end = file_size - 1

        if start > end or start >= file_size:
            self.send_error(416, "Range Not Satisfiable")
            return

        content_length = (end - start) + 1

        if is_range:
            self.send_response(206, "Partial Content")
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        else:
            self.send_response(200, "OK")

        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(content_length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        self.end_headers()

        if not send_body:
            return

        session_info = active_sessions.get(sid)
        cancel_event = session_info.get("cancel_event") if (session_info and not p_raw) else threading.Event()
        try:
            with open(local_path, "rb") as f:
                f.seek(start)
                rem = content_length
                chunk_sz = 256 * 1024
                while rem > 0 and not cancel_event.is_set():
                    buf = f.read(min(chunk_sz, rem))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    self.wfile.flush()
                    rem -= len(buf)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

def check_environment():
    """What is missing or degraded on this machine, so a broken setup shows at startup instead of on the first cast."""
    import importlib.util
    problems = []
    if not os.path.exists(YT_DLP_BIN):
        problems.append("yt-dlp not found: YouTube and generic links will not play")
    if not os.path.exists("/usr/bin/ffmpeg"):
        problems.append("/usr/bin/ffmpeg missing: live remux of YouTube/nextembed falls back to a slow full download (the bundled ffmpeg cannot read https)")
    if not (shutil.which("adb") or os.path.exists(os.path.expanduser("~/.local/bin/adb"))):
        problems.append("adb not found: the player app on the TV will not be started automatically")
    if not (shutil.which("node") or os.path.exists(NODE_BIN)):
        problems.append("node not found: yt-dlp YouTube extraction and kinogo/cinemar pages will fail")
    if importlib.util.find_spec("playwright") is None or not shutil.which("google-chrome"):
        problems.append("playwright or google-chrome missing: liveball links will not play (pip install -r requirements.txt)")
    return problems

class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # the TV drops connections on every stream switch: harmless, and its tracebacks hide real errors
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)
