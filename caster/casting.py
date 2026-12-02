"""Cast sessions: new_session, direct-stream proxying state, handle_cast_request, the queue and auto-next."""
import base64
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from extractors.tools import YT_DLP_BASE
from extractors.net import resolve_redirects, DL_HEADERS
from extractors.youtube import _ytdlp_cache, ytdlp_streams
from extractors.facebook import is_facebook, extract_facebook
from extractors.vk import extract_vk
from extractors.lsm import _lsm_sessions, is_replay_lsm, extract_replay_lsm, select_lsm_video_url, select_lsm_audio_url
from extractors.nextembed import is_nextembed, nextembed_resolve
from extractors.kinogo import resolve_kinogo_url, kinogo_fallback_url, is_blocked_site, is_kinogo
from extractors.rezka import is_rezka, rezka_episode_id, rezka_target_url, extract_rezka
from extractors.mover import is_mover, extract_mover
from extractors.liveball import is_liveball, extract_liveball, liveball_match_url
from extractors.sportacentrs import is_sportacentrs, extract_sportacentrs
from extractors.seasonvar import is_seasonvar, seasonvar_structure
from caster import state
from caster.state import CACHE_DIR, CURRENT_FILE, LOCAL_IP, SERVER_PORT, _direct_sessions, _inspect_cache, _notify_tv_listeners, active_sessions, app_state, cancel_session, cleanup_cache, hms_to_sec, nice_title, phase, session_lock, set_error, settings, tv_player_state
from caster.local_media import get_or_generate_local_thumb, is_local_file, probe_local_media, resolve_local_path
from caster.history import add_history, build_tv_favorites_payload, build_tv_history_payload, fetch_thumb, is_favorite, load_history, load_queue, queue_pop, update_history
from caster.tv import TV, adb_launch_tv_player, tv_cast_url, tv_get_position, tv_stop
from caster.links import ensure_media_info_cached, kinogo_extract_fresh, kinogo_title, neighbor_episode, normalize_url
from caster.streaming import _mp4_cache, download_and_stream_hls, download_and_stream_lsm, download_and_stream_mp4, download_dash, download_facebook, finish_mp4, probe_duration, resume_seek, stream_dash_live, stream_local_video, stream_nextembed_live

MAX_ACTIVE_SESSIONS = 3   # running sessions (ffmpeg/downloads) at once; rapid seeks otherwise pile them up
KEEP_FINISHED_SESSIONS = 20

def _prune_sessions():
    """Called under session_lock: cancel the oldest running sessions beyond the cap, forget old finished ones."""
    running = sorted(sid for sid, i in active_sessions.items() if i.get("active"))
    for sid in running[:-MAX_ACTIVE_SESSIONS]:
        cancel_session(active_sessions[sid])
    finished = sorted(sid for sid, i in active_sessions.items() if not i.get("active") and sid != state.current_session_id)
    for sid in finished[:-KEEP_FINISHED_SESSIONS]:
        active_sessions.pop(sid, None)
        _direct_sessions.pop(sid, None)

def new_session(keep_extra=(), seamless=False):
    """Cancel the running session and register a new one; returns (session_id, session_file)."""
    with session_lock:
        prev_file = None
        if state.current_session_id in active_sessions:
            prev_info = active_sessions[state.current_session_id]
            prev_file = prev_info.get("file")
            if not seamless:
                cancel_session(prev_info)
        session_id = int(time.time() * 1000)
        state.current_session_id = session_id
        session_file = os.path.join(CACHE_DIR, f"stream_{session_id}.ts")
        active_sessions[session_id] = {
            "file": session_file,
            "active": True,
            "cancel_event": threading.Event(),
            "procs": set(),
        }
        _prune_sessions()
        cached_mp4s = {e["path"] for e in _mp4_cache.values() if e.get("path")}
        keep_set = {session_file, *keep_extra, *cached_mp4s}
        if prev_file:
            keep_set.add(prev_file)
        cleanup_cache(keep=keep_set)
    return session_id, session_file

def _b64_encode_url(u):
    return base64.urlsafe_b64encode(u.encode("utf-8")).decode("ascii").rstrip("=")

def _b64_decode_url(token):
    if not token:
        return ""
    pad = "=" * ((4 - len(token) % 4) % 4)
    return base64.urlsafe_b64decode((token + pad).encode("ascii")).decode("utf-8", errors="ignore")

def rewrite_hls_playlist(m3u8_text, base_url, session_id):
    """Rewrite relative and absolute URLs inside an HLS playlist to proxy through /direct/hls.m3u8 and /direct/stream."""
    out_lines = []
    for raw_line in (m3u8_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            out_lines.append(raw_line)
            continue
        if line.startswith("#"):
            if 'URI="' in line:
                def _repl_uri(m):
                    uri_val = m.group(1)
                    abs_u = uri_val if uri_val.startswith("http") else urllib.parse.urljoin(base_url, uri_val)
                    enc = _b64_encode_url(abs_u)
                    low_u = abs_u.split("?")[0].lower()
                    route = "/direct/hls.m3u8" if low_u.endswith(".m3u8") else "/direct/stream"
                    return f'URI="{route}?v={session_id}&u={enc}"'
                out_lines.append(re.sub(r'URI="([^"]+)"', _repl_uri, raw_line))
            else:
                out_lines.append(raw_line)
            continue
        abs_u = line if line.startswith("http") else urllib.parse.urljoin(base_url, line)
        enc = _b64_encode_url(abs_u)
        low_u = abs_u.split("?")[0].lower()
        if low_u.endswith(".m3u8") or ".m3u8?" in abs_u.lower():
            out_lines.append(f"/direct/hls.m3u8?v={session_id}&u={enc}")
        else:
            out_lines.append(f"/direct/stream?v={session_id}&u={enc}")
    return "\n".join(out_lines) + "\n"

LONG_PAUSE_RECAST = 40 * 60  # seconds; cinemar tokens die after about an hour

def recast_if_expired(sid):
    """A direct link carries a token that dies (~1 h): after a long pause the TV gets errors once its buffer ends.
    Re-extract and restart from the TV position, as a manual re-cast from history would. Once per session, and
    only after 5 min so a link that is dead from the start does not loop."""
    info = active_sessions.get(sid)
    if sid != state.current_session_id or not info or info.get("recasting") or not info.get("recast"):
        return
    if time.time() - sid / 1000 < 300:
        return
    info["recasting"] = True
    print(f"[cast {sid % 100000}] direct link expired, re-casting from {tv_player_state.get('position')}")
    info["recast"]()

def start_direct_stream(session_id, title, stream_url, headers=None, kind="mp4", speed="1.0x", start_at=0, quality="720p"):
    """Launch Direct Stream Mode without downloading to media_cache/ or spawning ffmpeg."""
    info = active_sessions.get(session_id)
    if not info:
        return
    req_headers = {"User-Agent": "Mozilla/5.0"}
    if headers:
        req_headers.update(headers)
    resolved_url = stream_url
    if kind == "hls":
        try:
            resolved_url = resolve_redirects(stream_url, req_headers)
        except Exception:
            resolved_url = stream_url
    _direct_sessions[session_id] = {
        "url": resolved_url,
        "headers": req_headers,
        "kind": kind,
        "title": title,
        "quality": quality,
    }
    info["direct_stream"] = True
    info["direct_kind"] = kind
    info["direct_url"] = resolved_url
    info["direct_headers"] = req_headers
    info["start_at"] = float(start_at or 0)
    info["stream_offset"] = 0.0
    info["active"] = False
    info["resumed"] = True

    if kind == "hls":
        local_proxy_url = f"http://{LOCAL_IP}:{SERVER_PORT}/direct/hls.m3u8?v={session_id}"
    elif kind == "dash":
        local_proxy_url = f"http://{LOCAL_IP}:{SERVER_PORT}/direct/dash.mpd?v={session_id}"
    else:
        local_proxy_url = f"http://{LOCAL_IP}:{SERVER_PORT}/direct/stream?v={session_id}"

    if session_id == state.current_session_id:
        tv_player_state["duration"] = float(_direct_sessions.get(session_id, {}).get("duration") or 0.0)
        tv_player_state["position"] = float(start_at or 0)
        opts = dict(app_state.get("opts") or {})
        if speed:
            opts["speed"] = speed
        if quality:
            opts["quality"] = quality
        app_state.update(
            status="playing",
            stage="tv",
            status_text="Играет на ТВ (Прямой поток)",
            title=title,
            download_progress=100,
            download_speed="Direct Stream",
            opts=opts,
        )
    tv_cast_url(local_proxy_url, title)
    _notify_tv_listeners()

def handle_cast_request(url, translation_id=None, quality="720p", speed="1.0x", start_at=0, audio_idx=0, episode=None, translation_title=None, seamless=False):

    session_id, session_file = new_session(seamless=seamless)
    phase(session_id, "session created")
    info = active_sessions[session_id]
    info["start_at"] = start_at
    if not start_at:
        info["resumed"] = True

    if not seamless:
        # Stop TV immediately on brand-new cast request
        tv_player_state["stream_url"] = ""
        tv_player_state["session_id"] = 0
        tv_player_state["duration"] = 0.0
        tv_player_state["position"] = 0.0
        tv_stop()
        if tv_player_state.get("use_custom_player", True):
            threading.Thread(target=adb_launch_tv_player, daemon=True).start()
        time.sleep(0.2)
        phase(session_id, "tv stopped")

    page_url = url
    url = normalize_url(url)
    if not episode and is_rezka(url):
        episode = rezka_episode_id(url)
    if seamless:
        app_state.update(
            url=url,
            last_error="",
            error_hint="",
            episode=episode,
            opts={"translation_id": translation_id, "quality": quality, "speed": speed, "translation_title": translation_title},
        )
    else:
        app_state.update(status="preparing", stage="extract", status_text="Ищу видео", title="Подготовка…", url=url,
                         last_error="", error_hint="", download_progress=0, download_speed="0 MB/s",
                         total_size="0 MB", started_at=time.time(), audio_tracks=[], audio_index=0,
                         episode=episode,
                         opts={"translation_id": translation_id, "quality": quality, "speed": speed,
                               "translation_title": translation_title})
    ensure_media_info_cached(url)
    _notify_tv_listeners()

    def recast_from_here():
        """Restart this cast at the position the TV reached (used when a live remux dies mid-playback)."""
        _ytdlp_cache.pop((url, quality), None)  # the cached direct links may be what died
        at = int(float(tv_player_state.get("position") or 0))
        threading.Thread(
            target=handle_cast_request,
            kwargs=dict(url=url, translation_id=translation_id, quality=quality, speed=speed, start_at=at,
                        audio_idx=audio_idx, episode=episode, translation_title=translation_title, seamless=True),
            daemon=True,
        ).start()

    if session_id in active_sessions:
        active_sessions[session_id]["recast"] = recast_from_here

    def remember(title):
        had_thumb = any(h.get("url") == url and h.get("thumb") for h in load_history())
        add_history(title, url, episode=episode, quality=quality, speed=speed, translation_id=translation_id,
                    translation_title=translation_title)
        if not had_thumb:
            threading.Thread(target=fetch_thumb, args=(url,), daemon=True).start()

    try:
        if is_local_file(url):
            resolved_path = resolve_local_path(url)
            title = os.path.basename(resolved_path)
            probed_dur, audios = probe_local_media(resolved_path)
            if probed_dur > 0:
                tv_player_state["duration"] = probed_dur
            if speed and speed != "1.0x":
                title += f" ({speed})"
            remember(title)
            thumb = get_or_generate_local_thumb(resolved_path, probed_dur)
            if thumb:
                update_history(resolved_path, thumb=thumb)

            info["local_file"] = resolved_path
            info["start_at"] = float(start_at or 0)
            info["stream_offset"] = float(start_at or 0)
            info["active"] = True
            info["resumed"] = float(start_at or 0) < 10
            info["direct_stream"] = False

            if session_id == state.current_session_id:
                opts = dict(app_state.get("opts") or {})
                if speed:
                    opts["speed"] = speed
                app_state.update(
                    status="playing",
                    stage="tv",
                    status_text="Запуск с ноутбука…",
                    title=title,
                    download_progress=0,
                    download_speed="Файл на ноутбуке",
                    audio_tracks=audios,
                    audio_index=audio_idx,
                    opts=opts,
                )
            _notify_tv_listeners()
            threading.Thread(
                target=stream_local_video,
                args=(session_id, title, resolved_path, speed, audio_idx, start_at),
                daemon=True,
            ).start()
            return
        elif is_blocked_site(url):
            raise Exception("cloudflare: page is behind a bot check")
        if is_nextembed(url):
            title, master_url, track, ep_id = nextembed_resolve(url, episode, translation_id, translation_title)
            if not episode:
                episode = ep_id
                app_state["episode"] = ep_id
            phase(session_id, "nextembed resolved")
            if speed and speed != "1.0x":
                title += f" ({speed})"
            remember(title)
            ref = "https://api.kinogram.best/" if ("kinogram" in url or "gidonline" in url) else "https://api.nextembed.ws/"
            if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True) and track == 0:
                start_direct_stream(session_id, title, master_url, headers={"Referer": ref}, kind="hls", speed=speed, start_at=start_at, quality=quality)
            else:
                threading.Thread(target=stream_nextembed_live, args=(session_id, title, master_url, track, quality, speed, ref, start_at, recast_from_here), daemon=True).start()
        elif is_seasonvar(url):
            data = seasonvar_structure(url)
            fmap = data["files"].get(translation_id) or next(iter(data["files"].values()))
            episode = episode or next(iter(fmap))
            app_state["episode"] = episode
            stream_url = fmap.get(episode)
            if not stream_url:
                raise Exception("seasonvar: episode not found")
            title = f"{data['title']} {episode}" + (f" ({translation_title})" if translation_title and translation_id not in (None, "0") else "")
            phase(session_id, "seasonvar extracted")
            if speed and speed != "1.0x":
                title += f" ({speed})"
            remember(title)
            hdr = {"Referer": "https://seasonvar.ru/", "User-Agent": "Mozilla/5.0"}
            if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                start_direct_stream(session_id, title, stream_url, headers=hdr, kind="mp4", speed=speed, start_at=start_at, quality=quality)
            else:
                threading.Thread(target=download_and_stream_mp4, args=(session_id, title, stream_url, speed, audio_idx, start_at), daemon=True).start()
        elif "kinogo" in url or "cinemar.cc" in url:
            try:
                url, data = kinogo_extract_fresh(page_url, url, translation_id=translation_id, quality=quality, mode="stream",
                                                 episode=episode, translation_title=translation_title)
            except Exception as e:
                if "kinogo" not in page_url:
                    raise
                # site down, film gone from its player, or the page switched player: same title elsewhere
                fresh = resolve_kinogo_url(page_url)
                alt = fresh if fresh not in (url, page_url) and not is_kinogo(fresh) else kinogo_fallback_url(page_url)
                if not alt:
                    raise
                print(f"[cast {session_id % 100000}] kinogo player failed ({e}), same title on {alt}")
                return handle_cast_request(alt, quality=quality, speed=speed, start_at=start_at, audio_idx=audio_idx,
                                           episode=episode, seamless=seamless)
            if "kinogo" in page_url:
                url = page_url  # history and resume under the page: the cinemar link expires
                app_state["url"] = url
            phase(session_id, "kinogo extracted")
            title = kinogo_title(page_url, data.get("title", "Kinogo Media"))
            stream_url = data.get("stream_url")
            if speed and speed != "1.0x":
                title += f" ({speed})"
            remember(title)
            if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                start_direct_stream(session_id, title, stream_url, headers={"Referer": "https://cinemar.cc/"}, kind="hls", speed=speed, start_at=start_at, quality=quality)
            else:
                threading.Thread(target=download_and_stream_hls, args=(session_id, title, stream_url, {"Referer": "https://cinemar.cc/"}, speed, quality), daemon=True).start()
        elif "vkvideo.ru" in url or "vk.com/video" in url:
            title, stream_url = extract_vk(url)
            if speed and speed != "1.0x":
                title += f" ({speed})"
            remember(title)
            if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                start_direct_stream(session_id, title, stream_url, headers=None, kind="hls", speed=speed, start_at=start_at, quality=quality)
            else:
                threading.Thread(target=download_and_stream_hls, args=(session_id, title, stream_url, None, speed, quality), daemon=True).start()
        elif "tulsa-king.net" in url or "rezka" in url:
            title, stream_url, _ = extract_rezka(rezka_target_url(url, episode, translation_id), quality=quality)
            # a voice-over without this episode makes the site silently show another one: catch that
            em = re.match(r'^s(\d+)e(\d+)$', episode or "")
            tm = re.search(r'(\d+)\s+сезон(?:\s+(\d+)\s+сери)?', title)
            if em and tm and (int(tm.group(1)) != int(em.group(1)) or int(tm.group(2) or 0) != int(em.group(2))):
                raise Exception("voice-over unavailable for this episode")
            if translation_title and episode:
                title += f" ({translation_title})"
            if speed and speed != "1.0x":
                title += f" ({speed})"
            remember(title)
            if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                start_direct_stream(session_id, title, stream_url, headers=dict(DL_HEADERS), kind="mp4", speed=speed, start_at=start_at, quality=quality)
            else:
                threading.Thread(target=download_and_stream_mp4, args=(session_id, title, stream_url, speed, audio_idx, start_at), daemon=True).start()
        elif url.startswith("magnet:"):
            torr_data = json.dumps({"action": "add", "link": url, "save_to_db": True}).encode("utf-8")
            req = urllib.request.Request(f"http://{TV['ip']}:8090/torrents", data=torr_data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                res = json.loads(r.read().decode())
                h = res.get("hash")
            title = "Torrent Stream"
            stream_url = f"http://127.0.0.1:8090/stream?link={h}&index=1&play"
            tv_cast_url(stream_url, title)
            info["active"] = False
            app_state.update(status="playing", stage="tv", status_text="Играет через TorrServer", title=title)
            remember(title)
        elif is_replay_lsm(url):
            data = extract_replay_lsm(url, translation_id=translation_id, quality=quality)
            title = data.get("title", "LSM Replay")
            phase(session_id, "lsm extracted")

            chosen_tr = translation_id or data.get("selected_translation")
            tr_title = None
            if chosen_tr and data.get("translations"):
                for tr in data["translations"]:
                    if tr["id"] == chosen_tr:
                        tr_title = tr["title"]
                        break
            if tr_title and len(data.get("translations", [])) > 1:
                title += f" ({tr_title})"
            if speed and speed != "1.0x":
                title += f" ({speed})"

            remember(title)

            _lsm_sessions[session_id] = {
                "master_url": data["master_hls_url"],
                "final_master_url": data["final_master_url"],
                "raw_playlist": data["raw_playlist"],
                "chosen_lang": chosen_tr,
                "quality": quality,
                "is_live": data.get("is_live", True),
                "title": title,
                "url": url,
                "fetched_at": time.time(),
            }

            v_url = select_lsm_video_url(data.get("video_streams", {}), quality) or data.get("final_master_url") or data.get("master_hls_url")
            a_url = select_lsm_audio_url(data.get("audio_streams", {}), chosen_tr)
            is_live = data.get("is_live", True)

            threading.Thread(
                target=download_and_stream_lsm,
                args=(session_id, title, v_url, a_url, is_live, speed, quality),
                daemon=True,
            ).start()
        elif is_mover(url):
            title, stream_url, qualities, dur, thumb = extract_mover(url, quality=quality)
            phase(session_id, "mover extracted")
            if dur > 0:
                tv_player_state["duration"] = float(dur)
            if speed and speed != "1.0x":
                title += f" ({speed})"
            remember(title)
            if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                start_direct_stream(session_id, title, stream_url, headers={"Referer": "https://mover.uz/", "User-Agent": "Mozilla/5.0"}, kind="mp4", speed=speed, start_at=start_at, quality=quality)
            else:
                threading.Thread(target=download_and_stream_mp4, args=(session_id, title, stream_url, speed, audio_idx, start_at), daemon=True).start()
        elif is_liveball(url):
            data = extract_liveball(liveball_match_url(url, episode))
            title = data["title"]
            phase(session_id, "liveball extracted")
            remember(title)
            start_direct_stream(session_id, title, data["stream_url"], headers=data["headers"], kind="hls", speed=speed, start_at=0, quality=quality)
        elif is_sportacentrs(url):
            data = extract_sportacentrs(url, quality=quality)
            title = data.get("title", "Sportacentrs TV")
            phase(session_id, "sportacentrs extracted")
            if speed and speed != "1.0x":
                title += f" ({speed})"
            remember(title)
            if data.get("thumb"):
                update_history(url, thumb=data["thumb"])
            if data.get("is_live"):
                stream_url = data.get("stream_url")
                if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                    start_direct_stream(session_id, title, stream_url, headers=None, kind="hls", speed=speed, start_at=start_at, quality=quality)
                else:
                    threading.Thread(target=download_and_stream_hls, args=(session_id, title, stream_url, None, speed, quality), daemon=True).start()
            else:
                urls = data.get("urls") or [data.get("stream_url")]
                if len(urls) >= 2:
                    threading.Thread(target=download_dash, args=(session_id, title, urls[:2], speed, audio_idx), daemon=True).start()
                else:
                    stream_url = urls[0]
                    if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                        start_direct_stream(session_id, title, stream_url, headers=dict(DL_HEADERS), kind="mp4", speed=speed, start_at=start_at, quality=quality)
                    else:
                        threading.Thread(target=download_and_stream_mp4, args=(session_id, title, stream_url, speed, audio_idx, start_at), daemon=True).start()
        elif is_facebook(url):
            fb_data = extract_facebook(url, quality=quality)
            title = fb_data["title"]
            stream_url = fb_data["stream_url"]
            kind = fb_data["kind"]
            dur = fb_data["duration"]
            phase(session_id, "facebook extracted")
            if speed and speed != "1.0x":
                title += f" ({speed})"
            remember(title)
            if dur > 0:
                tv_player_state["duration"] = float(dur)
            if fb_data.get("thumb"):
                update_history(url, thumb=fb_data["thumb"])
            if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                start_direct_stream(session_id, title, stream_url, headers={"User-Agent": "Mozilla/5.0"}, kind=kind, speed=speed, start_at=start_at, quality=quality)
            else:
                threading.Thread(target=download_facebook, args=(session_id, title, url, speed, audio_idx, start_at, quality), daemon=True).start()
        else:
            is_youtube = bool(re.search(r'(youtube\.com|youtu\.be)/', url))
            q_val = quality.replace("p", "") if quality else "720"
            lines = []
            proc = None
            if is_youtube:
                title, urls, yt_dur = ytdlp_streams(url, quality)
                if speed and speed != "1.0x":
                    title += f" ({speed})"
                remember(title)
                if len(urls) == 2:
                    old = lambda: download_dash(session_id, title, urls, speed, audio_idx)
                    threading.Thread(target=stream_dash_live, args=(session_id, title, urls, yt_dur, start_at, speed, None, old, recast_from_here), daemon=True).start()
                elif len(urls) == 1 and ".m3u8" in urls[0]:
                    threading.Thread(target=download_and_stream_hls, args=(session_id, title, urls[0], None, speed, quality), daemon=True).start()
                else:
                    threading.Thread(target=download_dash, args=(session_id, title, urls, speed, audio_idx), daemon=True).start()
            else:
                cmd = YT_DLP_BASE + ["--get-title", "--get-url", "-f", f"best[height<={q_val}]/best", url]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                lines = proc.stdout.strip().splitlines()
            if is_youtube:
                pass
            elif len(lines) >= 3:
                # separate video/audio streams (DASH): download both in parallel and merge
                title = lines[0]
                if speed and speed != "1.0x":
                    title += f" ({speed})"
                remember(title)
                old = lambda: download_dash(session_id, title, lines[1:3], speed, audio_idx)
                threading.Thread(target=stream_dash_live, args=(session_id, title, lines[1:3], 0.0, start_at, speed, None, old, recast_from_here), daemon=True).start()
            elif len(lines) >= 2:
                direct_url = lines[1]
                title = nice_title(lines[0], direct_url)
                if speed and speed != "1.0x":
                    title += f" ({speed})"
                remember(title)
                if ".m3u8" in direct_url:
                    if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                        start_direct_stream(session_id, title, direct_url, headers=None, kind="hls", speed=speed, start_at=start_at, quality=quality)
                    else:
                        threading.Thread(target=download_and_stream_hls, args=(session_id, title, direct_url, None, speed, quality), daemon=True).start()
                else:
                    if tv_player_state.get("use_custom_player", True) and settings.get("direct_stream", True):
                        start_direct_stream(session_id, title, direct_url, headers=dict(DL_HEADERS), kind="mp4", speed=speed, start_at=start_at, quality=quality)
                    else:
                        threading.Thread(target=download_and_stream_mp4, args=(session_id, title, direct_url, speed, audio_idx, start_at), daemon=True).start()
            elif re.search(r'\.(mp4|m3u8|mkv|webm|ts|mov)(\?|$)', url, re.I):
                tv_cast_url(url, "Web Stream")
                info["active"] = False
                app_state.update(status="playing", stage="tv", status_text="Играет на ТВ", title="Web Stream")
                remember("Web Stream")
            else:
                last = (proc.stderr.strip().splitlines() or ["no output"])[-1]
                raise Exception("yt-dlp could not extract: " + last)
        if start_at >= 10:
            threading.Thread(target=resume_seek, args=(session_id, start_at), daemon=True).start()
    except Exception as e:
        info["active"] = False
        set_error(session_id, e)

def switch_audio(index):
    """Re-mux the already downloaded MP4 or local file with another audio track and resume at the same position."""
    info = active_sessions.get(state.current_session_id)
    url = app_state.get("url")
    if is_local_file(url):
        pos = int(tv_player_state.get("position") or 0)
        speed = (app_state.get("opts") or {}).get("speed", "1.0x")
        app_state["audio_index"] = index
        threading.Thread(
            target=handle_cast_request,
            kwargs=dict(
                url=url,
                speed=speed,
                start_at=pos,
                audio_idx=index,
                seamless=True,
            ),
            daemon=True,
        ).start()
        return True, ""
    src = info.get("src_mp4") if info else None
    if not src or not os.path.exists(src):
        return False, "Смена дорожки доступна только после загрузки файла"
    pos = hms_to_sec(tv_get_position()["rel_time"])
    title, speed = app_state["title"], info.get("speed", "1.0x")
    session_id, _ = new_session(keep_extra={src})
    new_info = active_sessions[session_id]
    new_info.update(src_mp4=src, speed=speed, start_at=pos, resumed=pos < 10)

    def work():
        try:
            finish_mp4(session_id, title, src, speed, index)
            resume_seek(session_id, pos)
        except Exception as e:
            new_info["active"] = False
            set_error(session_id, e)
    threading.Thread(target=work, daemon=True).start()
    return True, ""

def cast_queue_item(item_id=None):
    """Start the first queued item (or the one with `item_id`) and drop it from the queue; returns (ok, error)."""
    item = queue_pop(item_id)
    if not item:
        return False, "Очередь пуста"
    threading.Thread(target=handle_cast_request, kwargs=dict(
        url=item["url"], translation_id=item.get("translation_id"), quality=item.get("quality", "720p"),
        speed=item.get("speed", "1.0x"), episode=item.get("episode"),
        translation_title=item.get("translation_title")), daemon=True).start()
    return True, ""

def cast_neighbor(delta):
    """Cast the previous/next episode with the current options; returns (ok, error).
    «Next» takes the queue first, then the next episode of the current series."""
    if delta > 0 and load_queue():
        return cast_queue_item()
    target = neighbor_episode(app_state["url"], app_state.get("episode"), delta)
    if not target:
        return False, "Для этой ссылки нет %s серии" % ("следующей" if delta > 0 else "предыдущей")
    o = app_state.get("opts") or {}
    threading.Thread(target=handle_cast_request, kwargs=dict(
        url=target[0], translation_id=o.get("translation_id"), quality=o.get("quality", "720p"),
        speed=o.get("speed", "1.0x"), episode=target[1], translation_title=o.get("translation_title")), daemon=True).start()
    return True, ""

def tracker_loop():
    """Every few seconds: remember the playback position and start the next episode when one ends."""
    seen = {"sid": None, "playing": False, "rel": 0, "dur": 0, "fired": False}
    while True:
        time.sleep(4)
        try:
            url, sid, episode = app_state["url"], state.current_session_id, app_state.get("episode")
            if not url or app_state["status"] not in ("playing", "downloading"):
                continue
            if seen["sid"] != sid:
                seen.update(sid=sid, playing=False, rel=0, dur=0, fired=False)
            info = active_sessions.get(sid) or {}
            pos = tv_get_position()
            tv_state, rel, dur = pos["state"], hms_to_sec(pos["rel_time"]), hms_to_sec(pos["duration"])
            if tv_state == "PLAYING" or tv_state.startswith("PAUSED"):
                seen["playing"] = True
                if dur > 0:
                    seen["rel"], seen["dur"] = rel, dur
                if dur > 60 and rel > 5 and info.get("resumed", True):
                    update_history(url, episode, position=rel, duration=dur, completed=bool(rel >= dur * 0.90))
            elif tv_state in ("STOPPED", "NO_MEDIA_PRESENT") and seen["playing"] and not seen["fired"]:
                ended = seen["dur"] > 60 and seen["rel"] >= seen["dur"] - 25
                if ended and not info.get("active"):
                    seen["fired"] = True
                    update_history(url, episode, position=seen["dur"], duration=seen["dur"], completed=True)
                    if load_queue() or (settings["autonext"] and neighbor_episode(url, episode, 1)):
                        app_state.update(status="preparing", status_text="Включаю следующее из очереди" if load_queue() else "Включаю следующую серию")
                        cast_neighbor(1)
                    else:
                        app_state.update(status="idle", status_text="Воспроизведение завершено")
        except Exception as e:
            print("Tracker error:", e)

def build_tv_state_payload():
    page = app_state.get("url") or ""  # what the TV sends back (favorites, episodes): not the expiring cinemar link
    url = normalize_url(page)
    cached = _inspect_cache.get(url) or {}
    active_tv_sid = tv_player_state.get("session_id") or state.current_session_id
    info = active_sessions.get(active_tv_sid) or active_sessions.get(state.current_session_id) or {}
    stream_url = tv_player_state.get("stream_url") or ""
    is_direct = bool(info.get("direct_stream"))
    direct_kind = info.get("direct_kind") or "mp4"
    cdn_url = info.get("direct_url") or ""
    direct_headers = dict(info.get("direct_headers") or {})
    if is_direct and active_tv_sid:
        if direct_kind == "hls":
            direct_url = f"/direct/hls.m3u8?v={active_tv_sid}"
        elif direct_kind == "dash":
            direct_url = f"/direct/dash.mpd?v={active_tv_sid}"
        else:
            direct_url = f"/direct/stream?v={active_tv_sid}"
        mp4_url = direct_url
        ts_url = direct_url
    else:
        direct_url = ""
        mp4_url = f"/stream.mp4?v={active_tv_sid}" if active_tv_sid and stream_url else ""
        if active_tv_sid and stream_url:
            if "/lsm/" in stream_url or ".m3u8" in stream_url:
                ts_url = stream_url if stream_url.startswith("/") else (stream_url.replace(f"http://{LOCAL_IP}:{SERVER_PORT}", "") if stream_url.startswith(f"http://{LOCAL_IP}:{SERVER_PORT}") else stream_url)
            else:
                ts_url = f"/stream.ts?v={active_tv_sid}"
        else:
            ts_url = ""
    opts = dict(app_state.get("opts") or {})
    if "speed" not in opts or not opts["speed"]:
        opts["speed"] = "1.0x"
    if "quality" not in opts or not opts["quality"]:
        opts["quality"] = "720p"
    dur = float(tv_player_state.get("duration") or 0)
    if not is_direct and (dur >= 43200 or (dur == 0 and info.get("file") and not info.get("active") and os.path.exists(info["file"]))):
        probed = probe_duration(path=info.get("file") or CURRENT_FILE)
        tv_player_state["duration"] = probed if 0 < probed < 43200 else 0.0
        dur = tv_player_state["duration"]
    raw_seasons = cached.get("seasons", [])
    compact_seasons = [
        {
            "id": s.get("id"),
            "title": s.get("title"),
            "episodes": [{"id": e.get("id"), "title": e.get("title")} for e in (s.get("episodes") or [])],
        }
        for s in raw_seasons
    ]
    top_translations = cached.get("translations", [])
    if not top_translations and raw_seasons:
        first_eps = raw_seasons[0].get("episodes") or []
        if first_eps:
            top_translations = first_eps[0].get("translations") or []
    hist_payload = build_tv_history_payload()
    cur_hist_item = next((it for it in hist_payload if it.get("url") in (page, url)), None)
    cur_watched_eps = cur_hist_item.get("watched_episodes", {}) if cur_hist_item else {}
    cur_thumb = (cur_hist_item.get("thumb") if cur_hist_item else "") or cached.get("thumb") or ""
    return {
        "status": app_state.get("status", "idle"),
        "stage": app_state.get("stage", "extract"),
        "status_text": app_state.get("status_text", ""),
        "title": app_state.get("title") or tv_player_state.get("title") or "No media playing",
        "url": page,
        "stream_url": stream_url,
        "mp4_url": mp4_url,
        "ts_url": ts_url,
        "direct_stream": is_direct,
        "direct_kind": direct_kind if is_direct else "",
        "direct_url": direct_url,
        "cdn_url": cdn_url,
        "direct_headers": direct_headers,
        "session_id": active_tv_sid,
        "stream_offset": float(info.get("stream_offset") or 0),
        "is_active_download": bool(info.get("active")),
        "download_progress": app_state.get("download_progress", 0),
        "download_speed": app_state.get("download_speed", "0 MB/s"),
        "tv_state": tv_player_state.get("state", "STOPPED"),
        "position": float(tv_player_state.get("position") or 0),
        "duration": dur,
        "volume": int(tv_player_state.get("volume", 80)),
        "episode": app_state.get("episode"),
        "seasons": compact_seasons,
        "translations": top_translations,
        "qualities": cached.get("qualities", ["1080p", "720p", "480p", "360p"]),
        "speeds": cached.get("speeds", ["0.75x", "1.0x", "1.25x", "1.5x", "2.0x"]),
        "audio_tracks": app_state.get("audio_tracks", []),
        "audio_index": app_state.get("audio_index", 0),
        "opts": opts,
        "thumb": cur_thumb,
        "next_url": bool(url and neighbor_episode(url, app_state.get("episode"), 1)),
        "prev_url": bool(url and neighbor_episode(url, app_state.get("episode"), -1)),
        "command_seq": tv_player_state.get("command_seq", 0),
        "last_command": tv_player_state.get("last_command", {"seq": 0, "type": "none", "target": None}),
        "error": app_state.get("last_error", ""),
        "error_hint": app_state.get("error_hint", ""),
        "history": hist_payload,
        "favorites": build_tv_favorites_payload(),
        "is_favorite": is_favorite(page) or is_favorite(url),
        "watched_episodes": cur_watched_eps,
    }
